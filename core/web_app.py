from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from datetime import datetime
from glob import glob
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib.parse import parse_qs, urlparse
from urllib import request as urllib_request
from uuid import uuid4

from alignment import generate_alignment
from llm_providers import DEFAULT_PROVIDER, provider_presets_for_ui, resolve_provider
from manim_knowledge import (
    build_repair_feedback,
    classify_render_error,
    knowledge_sources_for_ui,
    precheck_manim_code,
    repair_recipes_for_ui,
    summarize_precheck_for_prompt,
)
from manim_agent import (
    DEFAULT_MODEL,
    DEFAULT_ZHIPU_ENDPOINT,
    PROJECT_ROOT,
    apply_runtime_compatibility_fixes,
    extract_python_only,
    generate_code_with_llm,
    is_placeholder_api_key,
    load_dotenv,
    load_system_prompt,
)

from vision_analysis import (
    MAX_VISION_REQUEST_BYTES,
    analyze_image_payload,
    disabled_vision_response,
    is_vision_public_enabled,
)

load_dotenv(PROJECT_ROOT / ".env")

GENERATED_DIR = PROJECT_ROOT / "generated"
RUNTIME_LOG_DIR = PROJECT_ROOT / "logs"
RUNTIME_LOG_PATH = RUNTIME_LOG_DIR / "web_runtime.log"
BUG_LOG_PATH = RUNTIME_LOG_DIR / "bug_trace.jsonl"
APP_VERSION = "web_app_v20260429_1"
MAX_RENDER_ATTEMPTS = 3
COMPLEX_PROMPT_MIN_LEN = 600
AEGIS_CLOUD_GENERATE_URL = os.getenv("AEGIS_CLOUD_GENERATE_URL", "").strip()
RENDER_BACKEND_URL = os.getenv("RENDER_BACKEND_URL", "http://127.0.0.1:5001").rstrip("/")
RENDER_BACKEND_API_KEY = os.getenv(
    "RENDER_BACKEND_API_KEY",
    os.getenv("MANIM_API_KEY", "dev-key-change-in-production"),
).strip()
VIDEO_CACHE: "OrderedDict[str, Path]" = OrderedDict()
VIDEO_CACHE_LOCK = threading.Lock()
VIDEO_CACHE_MAX = 50
JOB_STORE: dict[str, dict[str, Any]] = {}
JOB_STORE_LOCK = threading.Lock()
# G5 内存淘汰：job 数量上限 + TTL 惰性清理 + 单 job 事件封顶，防长跑进程膨胀。
JOB_STORE_MAX = 100
JOB_TTL_SECONDS = 2 * 60 * 60
JOB_EVENT_MAX = 500
# G6 请求体上限：generate/align/community 64KB、render 256KB；vision 沿用
# vision_analysis.MAX_VISION_REQUEST_BYTES（7MB，env 可覆盖），不破坏现有上传。
GENERATE_BODY_MAX_BYTES = 64 * 1024
RENDER_BODY_MAX_BYTES = 256 * 1024
# SVG 请求体更小（一条教学图 prompt）；64KB 足够且与 generate 对齐。
SVG_BODY_MAX_BYTES = 64 * 1024
# Instant SVG 服务端代理（方案：与主项目共用 key，前端零配置）。
# SVG_PROXY_PROVIDER/SVG_PROXY_MODEL 可显式指定；默认自动跟随 .env 中实际有 key 的 provider。
SVG_BODY_MAX_BYTES = 64 * 1024

# Local trial plans (auto-detect env keys)
LOCAL_TRIAL_PLANS = {
    "trial-minimax-direct": {
        "name": "免费试用 · MiniMax M3",
        "description": "本地内测免费额度：通过 MiniMax Token Plan 调用 MiniMax M3，作为默认教学脚本生成模型。",
        "model_label": "MiniMax M3 试用",
        "attempts": (
            {"provider_id": "minimax-token-cn", "env": "MINIMAX_API_KEY", "model": "MiniMax-M3"},
        ),
    },
}


def build_local_trial_config() -> dict[str, object]:
    """Build trial provider entries for local web app when env keys are present."""
    if os.getenv("AEGIS_ALLOW_TRIAL", "").strip() != "1":
        return {}
    available: dict[str, object] = {}
    for provider_id, plan in LOCAL_TRIAL_PLANS.items():
        has_any_key = any(
            os.getenv(str(att["env"]), "").strip()
            for att in plan["attempts"]
        )
        # G9: 试用入口仅在本地 key 实际可用时展示，消除「展示但必然失败」。
        if not has_any_key:
            continue
        available[provider_id] = {
            "id": provider_id,
            "name": plan["name"],
            "region": "trial",
            "defaultModel": plan["model_label"],
            "models": [plan["model_label"]],
            "requiresApiKey": False,
            "apiKeyPlaceholder": "内测免费试用，不需要填写 Key",
            "serverManaged": True,
            "hideApiKey": True,
            "hideBaseUrl": True,
            "lockModel": True,
            "displayProtocol": "免费试用",
            "description": plan["description"],
        }
    return available


def ensure_generated_dir() -> None:
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)


def aegis_generate_token() -> str:
    return os.getenv("AEGIS_GENERATE_TOKEN", "").strip()


INSTANT_SVG_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def access_script(local: bool, public: bool) -> str:
    # Never serialize a server secret. A remote user supplies authorization for this page only.
    if public:
        return '<script>window.aegisHeaders = async () => ({});</script>'
    if local:
        return '<script>window.aegisHeaders = async () => ({"X-Aegis-Local":"1"});</script>'
    return """<script>
    window.aegisHeaders = (() => {
      let value = "";
      return async () => {
        if (!window.isSecureContext) throw Error("请通过 HTTPS 访问后再授权。");
        if (!value) {
          const box = document.createElement("dialog");
          box.innerHTML = '<form method="dialog"><label>生成服务访问口令 <input type="password" autocomplete="off" autofocus required></label><button value="ok">确认</button><button formnovalidate value="cancel">取消</button></form>';
          document.body.append(box);
          const done = new Promise(resolve => box.addEventListener("close", resolve, {once:true}));
          box.showModal();
          await done;
          if (box.returnValue === "ok") value = box.querySelector("input").value.trim();
          box.remove();
          if (!value) throw Error("已取消授权");
        }
        return {"X-Aegis-Token": value};
      };
    })();
    </script>"""


def load_instant_svg_asset(rel: str, *, local: bool = False, public: bool = False) -> tuple[bytes, str] | None:
    """Serve the SVG client without embedding service credentials."""
    base_dir = (Path(__file__).resolve().parents[1] / "apps" / "instant-svg").resolve()
    target = (base_dir / (rel or "index.html")).resolve()
    if not str(target).startswith(str(base_dir)) or not target.is_file():
        return None
    content_type = INSTANT_SVG_CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
    if target.suffix.lower() == ".html":
        body = target.read_text(encoding="utf-8")
        inject = access_script(local, public) + "<script>window.AEGIS_SVG_PROXY = true;</script></head>"
        body = body.replace("</head>", inject, 1)
        return body.encode("utf-8"), content_type
    return target.read_bytes(), content_type


def ensure_runtime_log_dir() -> None:
    RUNTIME_LOG_DIR.mkdir(parents=True, exist_ok=True)


RUNTIME_LOG_LOCK = threading.Lock()
BUG_LOG_LOCK = threading.Lock()


def append_runtime_log(event: str, detail: str) -> None:
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    safe_detail = detail.replace("\n", " ").strip()
    line = f"[{timestamp}] {event} | {safe_detail}\n"
    # 只锁文件写入段：目录创建与格式化不持锁，避免高并发下串行化无关逻辑
    with RUNTIME_LOG_LOCK:
        ensure_runtime_log_dir()
        with RUNTIME_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line)


def build_request_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]


def safe_short_text(value: str, max_len: int = 300) -> str:
    cleaned = value.replace("\n", " ").strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3] + "..."


def prompt_fingerprint(prompt: str) -> str:
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    return digest[:16]


def is_complex_learning_prompt(prompt: str) -> bool:
    markers = (
        "$",
        "\\",
        "forall",
        "exists",
        "argmax",
        "argmin",
        "均衡",
        "效用",
        "最优反应",
        "纳什",
        "证明",
        "定义",
    )
    return len(prompt) >= COMPLEX_PROMPT_MIN_LEN or any(marker in prompt for marker in markers)


def compact_prompt_for_brief(prompt: str, max_len: int = 520) -> str:
    without_formula = re.sub(r"\$[^$]*\$", " [公式略] ", prompt)
    without_formula = re.sub(r"\\[A-Za-z]+", " ", without_formula)
    normalized = re.sub(r"\s+", " ", without_formula).strip()
    if len(normalized) <= max_len:
        return normalized
    return normalized[: max_len - 3].rstrip() + "..."


def build_teaching_brief(prompt: str) -> str:
    core_question = compact_prompt_for_brief(prompt)
    return "\n".join(
        [
            "教学 brief：把复杂问题先转换成可动画化结构，再写 Manim 代码。",
            f"用户问题摘要：{core_question}",
            "教学目标：解释这个抽象概念的含义、成立条件、关键直觉和一个最小例子。",
            "画面段落：1. 给出直觉场景；2. 展示关键对象和符号含义；3. 用动态变化说明条件；4. 总结结论。",
            "视觉策略：优先用坐标轴、集合、点、箭头、表格和高亮关系；不要把原始公式整段塞进画面。",
            "讲解策略：公式只保留必要符号，复杂推导改写成短句和分步说明。",
            "语言策略：默认使用中文标题、中文标签、中文阶段说明和中文结论；变量符号可以保留英文缩写，但必须用中文解释含义。",
            "排版策略：所有 Text 都写 font_size；长解释拆成 VGroup 多行短句，先 FadeOut 旧讲解再 FadeIn 新讲解；中文句子不要互相 Transform，避免过渡帧混字。",
            "时间策略：每个镜头只引入一个新经济对象；引入新对象前保留坐标轴、关键点或基准线作为认知锚点。",
            "消失规则：临时推导文字、过渡箭头、一次性阴影解释完就 FadeOut；不要让辅助标注长期堆在主图上。",
            "复现规则：原状态、变化后状态、补偿状态需要比较时，用半透明或小图例复现，不要重新从零画导致学生断线。",
            "比较静态策略：先呈现基准状态，再让价格线旋转、点移动或曲线平移；Slutsky/Hicks、税前/税后等多状态内容要分阶段或分屏。",
            "Manim 约束：使用 Text，不使用 Tex/MathTex；避免依赖 LaTeX；代码必须能在本地 Manim 版本稳定渲染。",
            "运行预算：默认生成 45-120 秒中等复杂度视频，8-20 个 self.play，适合分段渲染；避免复杂 LaggedStart、密集点阵、长等待和大量扇形/切片。",
        ]
    )


def model_for_attempt(provider: Any, requested_model: str, attempt: int) -> str:
    if attempt <= 1:
        return requested_model
    highspeed = f"{requested_model}-highspeed"
    models = tuple(getattr(provider, "models", ()) or ())
    if highspeed in models:
        return highspeed
    return requested_model


def append_bug_log(
    *,
    request_id: str,
    stage: str,
    severity: str,
    message: str,
    detail: str | None = None,
    context: dict[str, Any] | None = None,
) -> None:
    ensure_runtime_log_dir()
    entry: dict[str, Any] = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "requestId": request_id,
        "stage": stage,
        "severity": severity,
        "message": safe_short_text(message, 200),
    }
    if detail:
        entry["detail"] = safe_short_text(detail, 3000)
    if context:
        entry["context"] = context
    # 只锁文件写入段；条目构造不持锁
    with BUG_LOG_LOCK:
        ensure_runtime_log_dir()
        with BUG_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_recent_bug_entries(limit: int, request_id: str | None = None) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    if not BUG_LOG_PATH.exists():
        return []

    lines = BUG_LOG_PATH.read_text(encoding="utf-8").splitlines()
    if not lines:
        return []

    records: list[dict[str, Any]] = []
    for raw in reversed(lines):
        text = raw.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            if request_id and item.get("requestId") != request_id:
                continue
            records.append(item)
        if len(records) >= limit:
            break
    return records


def safe_scene_name(raw_name: str) -> str:
    candidate = re.sub(r"[^A-Za-z0-9_]", "", raw_name.strip())
    if not candidate:
        return "GeneratedScene"
    if not re.match(r"[A-Za-z_]", candidate[0]):
        candidate = f"Scene_{candidate}"
    return candidate


def detect_scene_name(code: str, fallback: str) -> str:
    match = re.search(r"class\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*Scene\s*\)", code)
    if match:
        return match.group(1)
    return fallback


RENDER_QUALITY_FLAGS = {"l": "-ql", "m": "-qm", "h": "-qh"}


def render_timeout_seconds() -> int:
    """渲染子进程超时：默认 600s，AEGIS_RENDER_TIMEOUT 可覆盖，非法值回落默认。"""
    raw = os.getenv("AEGIS_RENDER_TIMEOUT", "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 600
    return value if value > 0 else 600


def render_scene(scene_file: Path, scene_name: str, quality: str = "m") -> None:
    quality_flag = RENDER_QUALITY_FLAGS.get(quality, "-qm")
    cmd = [
        sys.executable,
        "-m",
        "manim",
        quality_flag,
        "--media_dir",
        "media",
        str(scene_file),
        scene_name,
    ]
    try:
        result = subprocess.run(
            cmd,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=render_timeout_seconds(),
        )
    except subprocess.TimeoutExpired as exc:
        # 超时归入现有失败分类：带「渲染超时」文案，供 classify_render_error 识别
        partial = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        raise RuntimeError(
            f"渲染超时：子进程超过 {render_timeout_seconds()} 秒未完成，已被终止。"
            + (partial.strip()[-1500:] if partial.strip() else "")
        ) from exc
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        detail = stderr or stdout or "Unknown render error."
        if len(detail) > 2500:
            detail = detail[-2500:]
        raise RuntimeError(detail)


def find_latest_video(scene_file: Path, scene_name: str) -> Path | None:
    candidates: list[Path] = []
    file_stem = scene_file.stem

    first_pattern = PROJECT_ROOT / "media" / "videos" / file_stem / "**" / f"{scene_name}.mp4"
    for p in glob(str(first_pattern), recursive=True):
        if "partial_movie_files" in p:
            continue
        candidates.append(Path(p))

    if not candidates:
        second_pattern = PROJECT_ROOT / "media" / "videos" / "**" / f"{scene_name}.mp4"
        for p in glob(str(second_pattern), recursive=True):
            if "partial_movie_files" in p:
                continue
            candidates.append(Path(p))

    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def register_video(path: Path) -> str:
    video_id = uuid4().hex
    with VIDEO_CACHE_LOCK:
        VIDEO_CACHE[video_id] = path
        VIDEO_CACHE.move_to_end(video_id)
        # LRU 上限：超限淘汰最久未访问的条目
        while len(VIDEO_CACHE) > VIDEO_CACHE_MAX:
            VIDEO_CACHE.popitem(last=False)
    return video_id


def touch_video_cache(video_id: str) -> Path | None:
    """读取视频路径并刷新 LRU 顺序（不存在返回 None）。"""
    with VIDEO_CACHE_LOCK:
        path = VIDEO_CACHE.get(video_id)
        if path is not None:
            VIDEO_CACHE.move_to_end(video_id)
        return path


def _prune_jobs_locked(now: datetime) -> None:
    """在持有 JOB_STORE_LOCK 时调用：按 TTL 惰性清理 + 数量上限淘汰最旧。"""
    if JOB_STORE:
        cutoff = now.timestamp() - JOB_TTL_SECONDS
        stale = [
            job_id
            for job_id, job in JOB_STORE.items()
            if _job_timestamp(job.get("updatedAt") or job.get("createdAt")) < cutoff
        ]
        for job_id in stale:
            JOB_STORE.pop(job_id, None)
    while len(JOB_STORE) > JOB_STORE_MAX:
        oldest_id = min(
            JOB_STORE,
            key=lambda job_id: _job_timestamp(
                JOB_STORE[job_id].get("updatedAt") or JOB_STORE[job_id].get("createdAt")
            ),
        )
        JOB_STORE.pop(oldest_id, None)


def _job_timestamp(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def create_job(prompt: str) -> str:
    job_id = build_request_id()
    now = datetime.now()
    timestamp = now.isoformat(timespec="seconds")
    with JOB_STORE_LOCK:
        JOB_STORE[job_id] = {
            "ok": True,
            "jobId": job_id,
            "requestId": job_id,
            "status": "queued",
            "stage": "queued",
            "currentStudentMessage": "任务已进入队列，正在准备拆解你的学习问题。",
            "events": [],
            "technicalEvents": [],
            "result": None,
            "error": None,
            "promptHash": prompt_fingerprint(prompt) if prompt else None,
            "createdAt": timestamp,
            "updatedAt": timestamp,
        }
        _prune_jobs_locked(now)
    return job_id


def emit_job_event(
    job_id: str,
    *,
    stage: str,
    student_message: str,
    technical_message: str = "",
    status: str | None = None,
    severity: str = "info",
    attempt: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    event: dict[str, Any] = {
        "time": now,
        "stage": stage,
        "severity": severity,
        "studentMessage": student_message,
    }
    if attempt is not None:
        event["attempt"] = attempt
    if metadata:
        event["metadata"] = metadata
    technical_event = {
        **event,
        "technicalMessage": technical_message or student_message,
    }
    with JOB_STORE_LOCK:
        job = JOB_STORE.get(job_id)
        if not job:
            return
        job["stage"] = stage
        if status:
            job["status"] = status
        job["currentStudentMessage"] = student_message
        job["events"].append(event)
        job["technicalEvents"].append(technical_event)
        # 事件封顶：超限丢最旧，快照仍返回（有界的）全量列表
        if len(job["events"]) > JOB_EVENT_MAX:
            del job["events"][:-JOB_EVENT_MAX]
        if len(job["technicalEvents"]) > JOB_EVENT_MAX:
            del job["technicalEvents"][:-JOB_EVENT_MAX]
        job["updatedAt"] = now


def finish_job(job_id: str, result: dict[str, Any]) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with JOB_STORE_LOCK:
        job = JOB_STORE.get(job_id)
        if not job:
            return
        job["status"] = "succeeded"
        job["stage"] = "complete"
        job["currentStudentMessage"] = "教学视频已经生成完成，讲稿段落也准备好了。"
        job["result"] = result
        job["updatedAt"] = now


def fail_job(job_id: str, error_payload: dict[str, Any], student_message: str) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with JOB_STORE_LOCK:
        job = JOB_STORE.get(job_id)
        if not job:
            return
        job["status"] = "failed"
        job["stage"] = "failed"
        job["currentStudentMessage"] = student_message
        job["error"] = error_payload
        job["updatedAt"] = now


def job_snapshot(job_id: str) -> dict[str, Any] | None:
    with JOB_STORE_LOCK:
        _prune_jobs_locked(datetime.now())
        job = JOB_STORE.get(job_id)
        if not job:
            return None
        return json.loads(json.dumps(job, ensure_ascii=False))


def probe_video_duration(path: Path) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None

    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    if result.returncode != 0:
        return None
    return optional_positive_float((result.stdout or "").strip())


def json_error(
    message: str,
    status: int = 400,
    detail: str | None = None,
    request_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    payload: dict[str, Any] = {"ok": False, "error": message}
    if detail:
        payload["detail"] = detail
    if request_id:
        payload["requestId"] = request_id
    return status, payload


def optional_positive_float(value: object) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def run_generate_job(job_id: str, payload: dict[str, Any]) -> None:
    prompt = str(payload.get("prompt", "")).strip()
    provider_id = str(payload.get("provider", DEFAULT_PROVIDER)).strip() or DEFAULT_PROVIDER
    provider = resolve_provider(provider_id)
    api_key = str(payload.get("apiKey", "")).strip()
    model = str(payload.get("model", "")).strip() or provider.default_model or DEFAULT_MODEL
    base_url = str(payload.get("baseUrl", "")).strip()
    endpoint = str(payload.get("endpoint", "")).strip()
    scene_name = safe_scene_name(str(payload.get("sceneName", "GeneratedScene")))
    no_render = bool(payload.get("noRender", False))
    quality = str(payload.get("quality", "m")).strip().lower()
    if quality not in RENDER_QUALITY_FLAGS:
        quality = "m"

    try:
        temperature = float(payload.get("temperature", 0.2))
    except (TypeError, ValueError):
        temperature = 0.2
    temperature = max(0.0, min(1.0, temperature))

    # Resolve local trial plans (server-managed keys from env)
    trial_plan = LOCAL_TRIAL_PLANS.get(provider_id)
    if trial_plan and provider_id not in build_local_trial_config():
        fail_job(job_id, {"ok": False, "error": "Trial disabled."}, "当前未启用该试用服务。")
        return
    if trial_plan:
        resolved_trial = None
        for attempt in trial_plan["attempts"]:
            env_key = os.getenv(str(attempt["env"]), "").strip()
            if env_key:
                resolved_trial = attempt
                resolved_trial_api_key = env_key
                break
        if resolved_trial:
            provider_id = str(resolved_trial["provider_id"])
            provider = resolve_provider(provider_id)
            api_key = resolved_trial_api_key
            model = str(resolved_trial["model"]) or provider.default_model or DEFAULT_MODEL
            base_url = ""
            endpoint = ""
        else:
            emit_job_event(
                job_id,
                status="failed",
                stage="validation",
                student_message="本地试用模型未配置：请设置 MINIMAX_API_KEY 环境变量。",
                technical_message="LOCAL_TRIAL_NO_KEYS_CONFIGURED"
            )
            fail_job(
                job_id,
                {
                    "ok": False,
                    "error": "Local trial keys not configured.",
                    "detail": "Please set MINIMAX_API_KEY env var.",
                    "requestId": job_id,
                },
                "本地试用模型未配置：请设置 MINIMAX_API_KEY 环境变量。",
            )
            return

    request_context = {
        "provider": provider.id,
        "providerName": provider.name,
        "apiType": provider.api_type,
        "model": model,
        "baseUrl": base_url or provider.base_url,
        "endpoint": endpoint or provider.base_url,
        "sceneNameInput": scene_name,
        "temperature": temperature,
        "noRender": no_render,
        "promptLen": len(prompt),
        "promptHash": prompt_fingerprint(prompt) if prompt else None,
    }

    emit_job_event(
        job_id,
        status="running",
        stage="validation",
        student_message="正在确认你的问题足够清楚，并准备拆成教学动画。",
        technical_message=f"provider={provider.id} model={model}",
    )

    if len(prompt) < 6:
        detail = "Please provide a clearer learning question."
        append_bug_log(
            request_id=job_id,
            stage="validation",
            severity="warn",
            message="Prompt is too short",
            detail=detail,
            context=request_context,
        )
        fail_job(
            job_id,
            {"ok": False, "error": "Prompt is too short.", "detail": detail, "requestId": job_id},
            "这个问题还不够明确，需要补充你想理解的概念或例子。",
        )
        return

    if provider.requires_api_key and not api_key:
        detail = f"Please paste your own {provider.name} API key in the form."
        append_bug_log(
            request_id=job_id,
            stage="validation",
            severity="warn",
            message="Missing API key",
            detail=detail,
            context=request_context,
        )
        fail_job(
            job_id,
            {"ok": False, "error": "Missing API key.", "detail": detail, "requestId": job_id},
            "模型服务还没有可用凭证，暂时不能开始生成动画。",
        )
        return

    if is_placeholder_api_key(api_key):
        detail = "Please use a real key generated in your own account."
        append_bug_log(
            request_id=job_id,
            stage="validation",
            severity="warn",
            message="Placeholder API key detected",
            detail=detail,
            context=request_context,
        )
        fail_job(
            job_id,
            {"ok": False, "error": "Placeholder API key detected.", "detail": detail, "requestId": job_id},
            "检测到示例 Key，暂时不能调用真实模型生成动画。",
        )
        return

    ensure_generated_dir()
    resolved_endpoint = endpoint or provider.base_url
    provider_name = provider.name
    max_attempts = MAX_RENDER_ATTEMPTS
    retry_feedback = ""
    last_code = ""
    last_scene_file: Path | None = None
    last_scene_name = scene_name
    last_notes: list[str] = []
    last_precheck: list[Any] = []
    teaching_brief = build_teaching_brief(prompt) if is_complex_learning_prompt(prompt) else ""

    if teaching_brief:
        emit_job_event(
            job_id,
            stage="brief",
            student_message="这个问题比较复杂，先把它拆成教学目标、画面段落和可动画化结构。",
            technical_message="TEACHING_BRIEF_CREATED",
            metadata={"briefLength": len(teaching_brief), "promptLength": len(prompt)},
        )

    for attempt in range(1, max_attempts + 1):
        active_model = model_for_attempt(provider, model, attempt)
        effective_prompt = teaching_brief or prompt
        if retry_feedback:
            effective_prompt = f"{effective_prompt}\n\n{retry_feedback}"

        try:
            emit_job_event(
                job_id,
                stage="model",
                student_message=f"正在生成第 {attempt} 版 Manim 教学脚本，把问题转换成可播放的动画结构。",
                technical_message=f"MODEL_REQUEST_START attempt={attempt}/{max_attempts} provider={provider.id} model={active_model}",
                attempt=attempt,
            )
            append_runtime_log(
                "MODEL_REQUEST_START",
                f"request_id={job_id} attempt={attempt}/{max_attempts} provider={provider.id} model={active_model} endpoint={resolved_endpoint}",
            )
            raw_code, provider_name, resolved_endpoint = generate_code_with_llm(
                provider_id=provider.id,
                api_key=api_key,
                base_url=base_url or None,
                endpoint=(endpoint or DEFAULT_ZHIPU_ENDPOINT) if provider.id == "zhipu" else None,
                model=active_model,
                system_prompt=load_system_prompt(),
                user_prompt=effective_prompt,
                temperature=temperature,
            )
            request_context["endpoint"] = resolved_endpoint
            code = extract_python_only(raw_code)
            code, notes = apply_runtime_compatibility_fixes(code)
            precheck_issues = precheck_manim_code(code, scene_name)
            last_precheck = precheck_issues
            if notes:
                append_runtime_log(
                    "COMPATIBILITY_FIX",
                    f"request_id={job_id} attempt={attempt}/{max_attempts} {'; '.join(notes)}",
                )
            emit_job_event(
                job_id,
                stage="precheck",
                student_message="正在用 Manim 规则库检查场景结构、文字、坐标轴和常见不稳定写法。",
                technical_message=f"precheck issues={len(precheck_issues)} compatibility_notes={len(notes)}",
                attempt=attempt,
                metadata={
                    "precheckIssues": [
                        {
                            "category": issue.category,
                            "severity": issue.severity,
                            "studentMessage": issue.student_message,
                            "technicalMessage": issue.technical_message,
                            "repairHint": issue.repair_hint,
                            "sourceIds": list(issue.source_ids),
                        }
                        for issue in precheck_issues
                    ],
                    "compatibilityNotes": notes,
                },
            )
            append_runtime_log(
                "MODEL_REQUEST_OK",
                f"request_id={job_id} attempt={attempt}/{max_attempts} provider={provider.id} model={active_model} chars={len(code)}",
            )
        except Exception as exc:
            detail = str(exc)
            append_runtime_log(
                "MODEL_REQUEST_FAIL",
                f"request_id={job_id} attempt={attempt}/{max_attempts} provider={provider.id} model={active_model} endpoint={resolved_endpoint} error={detail}",
            )
            append_bug_log(
                request_id=job_id,
                stage="model",
                severity="error",
                message="Model request failed",
                detail=detail,
                context={**request_context, "attempt": attempt, "maxAttempts": max_attempts, "model": active_model},
            )
            if attempt < max_attempts:
                retry_feedback = (
                    "# Model request failed\n"
                    "The previous model call did not return a script. Keep the answer shorter, use the teaching brief, "
                    "avoid long formulas, and output only complete Manim Python code.\n"
                    f"Failure detail: {detail[-800:]}"
                )
                emit_job_event(
                    job_id,
                    stage="repair",
                    student_message="模型这次没有及时返回，正在压缩教学 brief 并换更快的生成方式重试。",
                    technical_message=f"MODEL_REQUEST_RETRY detail={detail}",
                    severity="warn",
                    attempt=attempt,
                )
                continue
            fail_job(
                job_id,
                {"ok": False, "error": "Model request failed.", "detail": detail, "requestId": job_id},
                "模型生成阶段连续失败，暂时还没有形成可用动画脚本。",
            )
            return

        blocking_precheck = [issue for issue in precheck_issues if issue.severity == "error"]
        if blocking_precheck and attempt < max_attempts:
            retry_feedback = summarize_precheck_for_prompt(blocking_precheck)
            emit_job_event(
                job_id,
                stage="repair",
                student_message="规则库发现这版脚本还不能稳定播放，正在先修好场景结构再渲染。",
                technical_message=retry_feedback,
                severity="warn",
                attempt=attempt,
            )
            append_bug_log(
                request_id=job_id,
                stage="precheck",
                severity="warn",
                message="Pre-render rule check requested repair",
                detail=retry_feedback,
                context={**request_context, "attempt": attempt, "maxAttempts": max_attempts},
            )
            continue

        detected_scene_name = detect_scene_name(code, scene_name)
        filename = f"scene_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:8]}.py"
        scene_file = GENERATED_DIR / filename
        scene_file.write_text(code.strip() + "\n", encoding="utf-8")
        last_code = code
        last_scene_file = scene_file
        last_scene_name = detected_scene_name
        last_notes = notes

        response: dict[str, Any] = {
            "ok": True,
            "requestId": job_id,
            "provider": provider.id,
            "providerName": provider_name,
            "endpoint": resolved_endpoint,
            "sceneName": detected_scene_name,
            "code": code,
            "codeFile": str(scene_file.relative_to(PROJECT_ROOT)),
            "attempt": attempt,
            "maxAttempts": max_attempts,
            "teachingBrief": teaching_brief or None,
            "knowledgeSources": knowledge_sources_for_ui(),
            "repairRecipes": repair_recipes_for_ui(),
        }
        if notes:
            response["warnings"] = notes
        if precheck_issues:
            response["precheckIssues"] = [
                {
                    "category": issue.category,
                    "severity": issue.severity,
                    "studentMessage": issue.student_message,
                    "technicalMessage": issue.technical_message,
                    "repairHint": issue.repair_hint,
                    "sourceIds": list(issue.source_ids),
                }
                for issue in precheck_issues
            ]

        if no_render:
            response["message"] = "Code generated successfully. Render skipped."
            append_runtime_log("GENERATE_SKIP_RENDER", f"request_id={job_id} file={scene_file.name} scene={detected_scene_name}")
            emit_job_event(
                job_id,
                stage="complete",
                student_message="脚本已经生成完成，这次按你的选择跳过了视频渲染。",
                technical_message=f"GENERATE_SKIP_RENDER file={scene_file.name}",
                attempt=attempt,
            )
            finish_job(job_id, response)
            return

        try:
            emit_job_event(
                job_id,
                stage="render",
                student_message="正在渲染动画，检查画面能否清楚表达这个概念。",
                technical_message=f"RENDER_START file={scene_file.name} scene={detected_scene_name}",
                attempt=attempt,
            )
            render_scene(scene_file, detected_scene_name, quality)
            video_path = find_latest_video(scene_file, detected_scene_name)
            if video_path is None:
                raise RuntimeError("Render completed but output video was not found.")
            video_duration = probe_video_duration(video_path)
            response["videoId"] = register_video(video_path)
            if video_duration is not None:
                response["videoDuration"] = video_duration
            emit_job_event(
                job_id,
                stage="alignment",
                student_message="视频已经出来，正在把讲稿段落和画面时间对应起来。",
                technical_message="ALIGNMENT_FALLBACK initial metadata alignment",
                attempt=attempt,
            )
            response["alignment"] = generate_alignment(
                prompt=prompt,
                code=code,
                scene_name=detected_scene_name,
                video_duration=video_duration,
                llm_call=None,
            )
            append_runtime_log(
                "ALIGNMENT_FALLBACK",
                f"request_id={job_id} scene={detected_scene_name} reason=initial_response_uses_fast_metadata_alignment",
            )
            response["message"] = "动画生成完成，视频可以播放了。"
            if attempt > 1:
                response["message"] += f" 第 {attempt} 次自动重试成功。"
            append_runtime_log(
                "RENDER_OK",
                f"request_id={job_id} attempt={attempt}/{max_attempts} file={scene_file.name} scene={detected_scene_name} video={video_path}",
            )
            finish_job(job_id, response)
            return
        except Exception as exc:
            detail = str(exc)
            classification = classify_render_error(detail)
            append_runtime_log(
                "RENDER_FAIL",
                f"request_id={job_id} attempt={attempt}/{max_attempts} file={scene_file.name} scene={detected_scene_name} category={classification.category} error={detail}",
            )
            append_bug_log(
                request_id=job_id,
                stage="render",
                severity="error",
                message="Render failed",
                detail=detail,
                context={
                    **request_context,
                    "attempt": attempt,
                    "maxAttempts": max_attempts,
                    "sceneNameDetected": detected_scene_name,
                    "codeFile": str(scene_file.relative_to(PROJECT_ROOT)),
                    "warnings": notes,
                    "errorCategory": classification.category,
                    "repairRecipes": list(classification.recipe_ids),
                },
            )
            emit_job_event(
                job_id,
                stage="repair",
                student_message=classification.student_message,
                technical_message=f"{classification.technical_message} Error: {detail[-800:]}",
                severity="warn",
                attempt=attempt,
                metadata={
                    "errorCategory": classification.category,
                    "repairRecipes": list(classification.recipe_ids),
                },
            )
            if attempt < max_attempts:
                retry_feedback = build_repair_feedback(
                    original_prompt=prompt,
                    render_error=detail,
                    classification=classification,
                    precheck_issues=precheck_issues,
                    attempt=attempt + 1,
                )
                append_runtime_log("RENDER_RETRY", f"request_id={job_id} next_attempt={attempt + 1}/{max_attempts}")
                continue

            err = {
                "ok": False,
                "error": f"Render failed after {max_attempts} attempts.",
                "detail": detail,
                "requestId": job_id,
                "attempt": attempt,
                "maxAttempts": max_attempts,
                "code": last_code,
                "sceneName": last_scene_name,
                "errorCategory": classification.category,
                "studentMessage": classification.student_message,
                "repairRecipes": list(classification.recipe_ids),
            }
            if last_scene_file is not None:
                err["codeFile"] = str(last_scene_file.relative_to(PROJECT_ROOT))
            if last_notes:
                err["warnings"] = last_notes
            if last_precheck:
                err["precheckIssues"] = [
                    {
                        "category": issue.category,
                        "severity": issue.severity,
                        "studentMessage": issue.student_message,
                        "technicalMessage": issue.technical_message,
                        "repairHint": issue.repair_hint,
                        "sourceIds": list(issue.source_ids),
                    }
                    for issue in last_precheck
                ]
            fail_job(
                job_id,
                err,
                "系统已经尝试多次重写这段动画，但这次还没有生成清晰稳定的视频。",
            )
            return


def make_index_html(*, local: bool = False, public: bool = False) -> str:
    provider_config = provider_presets_for_ui()
    local_trial = build_local_trial_config()
    if local_trial:
        provider_config["providers"] = {**local_trial, **provider_config["providers"]}
        provider_config["regionLabels"] = {
            "trial": "内测免费试用",
            **provider_config.get("regionLabels", {}),
        }
        if "trial-minimax-direct" in local_trial:
            provider_config["defaultProvider"] = "trial-minimax-direct"
    provider_config_json = json.dumps(provider_config, ensure_ascii=False)
    vision_enabled = is_vision_public_enabled()
    vision_hidden_attr = "" if vision_enabled else " hidden"
    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Aegis 可视化工作台</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='88'>📐</text></svg>" />
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://cdn.jsdelivr.net/npm/lxgw-wenkai-screen-webfont@1.1.0/style.css" rel="stylesheet" />
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600&family=Noto+Serif+SC:wght@400;500;600&display=swap" rel="stylesheet" />
  <script>
    window.MathJax = {{
      startup: {{ typeset: false }},
      tex: {{ inlineMath: [["\\\\(", "\\\\)"], ["$", "$"]], displayMath: [["\\\\[", "\\\\]"], ["$$", "$$"]] }},
      options: {{ skipHtmlTags: ["script", "noscript", "style", "textarea", "pre", "code"] }}
    }};
  </script>
  <script async src="https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-chtml.js"></script>
  <style>
    :root {{
      --serif: "LXGW WenKai Screen", "LXGW WenKai", "Noto Serif SC", "PingFang SC", "Songti SC", serif;
      --sans: var(--serif);
      --mono: "JetBrains Mono", "SF Mono", Consolas, monospace;
      --bg: #17171b;
      --bg-2: #1f1f26;
      --bg-3: #2a2a33;
      --fg: #f0f0f3;
      --fg-bright: #f0f0f3;
      --muted: rgba(235, 235, 245, 0.62);
      --muted-2: rgba(235, 235, 245, 0.80);
      --accent: #4a8ed6;
      --accent-2: #78b4f0;
      --accent-3: #d6d6de;
      --danger: #cf7a5f;
      --ok: #6fae8a;
      --code-bg: #121216;
      --border: rgba(255, 255, 255, 0.10);
      --border-light: rgba(255, 255, 255, 0.18);
      --pixel: #78b4f0;
      --radius: 12px;
      --radius-lg: 16px;
      --speed: 200ms;
      --ease-out: cubic-bezier(0.23, 1, 0.32, 1);
      --ease-soft: cubic-bezier(0.22, 1, 0.36, 1);
      --ease-drawer: cubic-bezier(0.32, 0.72, 0, 1);
      --accent-tint: rgba(120, 180, 240, 0.16);
      --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.35), 0 4px 16px rgba(0, 0, 0, 0.30);
      --shadow-md: 0 16px 42px rgba(0, 0, 0, 0.45);
    }}
    [data-theme="light"] {{
      --bg: #f2f2f7;
      --bg-2: #fffdf8;
      --bg-3: #e9e9ee;
      --fg: #1c1c1e;
      --fg-bright: #1c1c1e;
      --muted: rgba(60, 60, 67, 0.62);
      --muted-2: rgba(60, 60, 67, 0.80);
      --accent: #2f6cb3;
      --accent-2: #2b6cb8;
      --accent-3: #3d3d3a;
      --danger: #b3563e;
      --ok: #3f7a5a;
      --code-bg: #2a2a33;
      --border: rgba(60, 60, 60, 0.12);
      --border-light: rgba(60, 60, 60, 0.22);
      --pixel: #2f6cb3;
      --accent-tint: rgba(120, 180, 240, 0.16);
      --shadow-sm: 0 1px 2px rgba(37, 55, 84, 0.05), 0 4px 16px rgba(37, 55, 84, 0.06);
      --shadow-md: 0 16px 42px rgba(37, 55, 84, 0.10);
    }}

    * {{ box-sizing: border-box; margin: 0; padding: 0; }}

    body {{
      background: var(--bg);
      color: var(--fg);
      font-family: var(--serif);
      font-size: 14px;
      line-height: 1.55;
      letter-spacing: 0.1pt;
      min-height: 100vh;
      overflow-x: hidden;
    }}

    /* ── Shell ── */
    .shell {{
      position: relative;
      z-index: 1;
      width: min(1180px, 94vw);
      margin: 34px auto 44px;
      display: grid;
      gap: 24px;
      grid-template-columns: minmax(360px, 0.9fr) minmax(420px, 1.1fr);
      animation: shell-in 420ms ease-out both;
    }}

    body.learning-mode .shell {{
      width: min(1500px, 96vw);
      grid-template-columns: minmax(320px, 0.52fr) minmax(780px, 1.48fr);
      align-items: start;
    }}

    /* ── Panel ── */
    .panel {{
      background: var(--bg-2);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      overflow: hidden;
      position: relative;
      box-shadow: 0 12px 36px rgba(20, 20, 19, 0.06);
    }}

    .panel::after {{
      content: '';
      position: absolute;
      inset: 0;
      pointer-events: none;
      box-shadow: inset 0 0 0 1px rgba(27,54,93,0.025);
    }}

    /* ── Form ── */
    .form-wrap {{
      padding: 18px 28px 26px;
      display: grid;
      gap: 14px;
      scroll-margin-top: 76px; /* 返回编辑滚动定位时避开吸顶 topbar */
    }}

    .field {{
      display: grid;
      gap: 4px;
      animation: field-in var(--speed) ease-out both;
    }}
    .field:nth-child(1) {{ animation-delay: 30ms; }}
    .field:nth-child(2) {{ animation-delay: 70ms; }}
    .field:nth-child(3) {{ animation-delay: 110ms; }}

    label {{
      font-size: 0.8rem;
      font-family: var(--mono);
      color: var(--accent);
      letter-spacing: 0.5px;
      text-transform: uppercase;
    }}

    .help {{
      margin-top: -2px;
      color: var(--muted-2);
      font-size: 0.78rem;
    }}

    input, select, textarea {{
      width: 100%;
      border: 1px solid var(--border);
      border-radius: var(--radius);
      font: inherit;
      background: #fffefa;
      color: var(--fg-bright);
      padding: 10px 12px;
      transition: border-color var(--speed), box-shadow var(--speed), background var(--speed);
      outline: none;
    }}

    textarea {{
      min-height: 72px;
      resize: vertical;
      line-height: 1.45;
    }}

    input:focus, select:focus, textarea:focus {{
      border-color: var(--accent);
      box-shadow: 0 0 0 3px #E4ECF5;
      background: #ffffff;
    }}

    .vision-drop-zone {{
      border: 1px dashed var(--border);
      border-radius: var(--radius);
      background: #fffefa;
      padding: 14px;
      display: grid;
      gap: 8px;
      color: var(--muted);
    }}
    .vision-drop-zone.drag-over {{
      border-color: var(--accent);
      background: #EEF2F7;
    }}
    .vision-drop-zone input {{
      padding: 0;
      border: none;
      background: transparent;
    }}
    .vision-confirm-card {{
      display: none;
      border: 1px solid var(--border-light);
      border-radius: var(--radius);
      background: var(--bg-2);
      padding: 14px;
      gap: 10px;
    }}
    .vision-confirm-card.visible {{
      display: grid;
    }}
    .vision-confirm-actions {{
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .vision-analysis-text {{
      color: var(--fg);
      font-size: 0.86rem;
      line-height: 1.55;
      white-space: pre-wrap;
    }}
    .vision-details {{
      color: var(--muted);
      font-size: 0.82rem;
    }}

    .prompt-preview {{
      display: none;
      border: 1px dashed var(--border-light);
      border-radius: var(--radius);
      background: #fffefa;
      padding: 10px 12px;
      color: var(--fg);
      font-size: 0.84rem;
      line-height: 1.5;
    }}
    .prompt-preview.visible {{ display: block; }}
    .prompt-preview-label {{
      display: block;
      margin-bottom: 6px;
      color: var(--accent);
      font-family: var(--mono);
      font-size: 0.7rem;
      text-transform: uppercase;
    }}

    .rich-text strong {{ font-weight: 500; color: var(--fg-bright); }}
    .rich-text code {{
      font-family: var(--mono);
      color: var(--accent-3);
      background: #EEF2F7;
      border: 1px solid #E4ECF5;
      border-radius: 3px;
      padding: 1px 4px;
      font-size: 0.88em;
    }}

    .row {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }}

    .key-row {{
      display: grid;
      grid-template-columns: 1fr auto;
      gap: 8px;
    }}

    .provider-meta {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      color: var(--muted);
      font-size: 0.78rem;
    }}

    .provider-pill {{
      display: inline-flex;
      align-items: center;
      border-radius: 999px;
      border: 1px solid var(--border-light);
      padding: 3px 8px;
      background: #fffefa;
      font-family: var(--mono);
      color: var(--muted);
      font-size: 0.72rem;
    }}

    .provider-doc {{
      color: var(--accent);
      text-decoration: none;
      border-bottom: 1px solid #D0DCE9;
    }}
    .provider-doc.hidden {{ display: none; }}

    /* ── Buttons ── */
    .tiny-btn, .btn, .ghost-btn {{
      font-family: var(--mono);
      font-weight: 600;
      border-radius: var(--radius);
      cursor: pointer;
      border: none;
      transition: opacity var(--speed), transform var(--speed);
    }}

    .tiny-btn {{
      padding: 0 12px;
      color: #faf9f5;
      background: var(--accent);
      min-width: 56px;
      font-size: 0.78rem;
      height: 36px;
    }}
    .tiny-btn:hover {{ opacity: 0.85; }}

    .btn {{
      margin-top: 2px;
      padding: 12px 16px;
      color: #faf9f5;
      background: var(--accent);
      letter-spacing: 0.5px;
      font-size: 0.84rem;
      text-transform: uppercase;
    }}
    .btn:hover {{ opacity: 0.9; transform: translateY(-1px); }}
    .btn[disabled] {{ opacity: 0.45; cursor: wait; transform: none; }}

    .ghost-btn {{
      padding: 6px 10px;
      border: 1px solid var(--border-light);
      background: #fffefa;
      color: var(--accent);
      font-size: 0.74rem;
    }}
    .ghost-btn:hover {{ color: var(--fg); border-color: var(--accent); }}

    .check-row {{
      display: flex;
      align-items: center;
      gap: 10px;
      color: var(--muted);
      font-size: 0.86rem;
    }}
    .check-row input {{
      width: 16px;
      height: 16px;
      accent-color: var(--accent);
      padding: 0;
    }}

    /* ── Status ── */
    .status-box {{
      padding: 10px 12px;
      border-radius: var(--radius);
      border: 1px solid var(--border);
      background: #fffefa;
      color: var(--muted);
      min-height: 44px;
      display: flex;
      align-items: center;
      line-height: 1.45;
      font-size: 0.86rem;
    }}
    .status-box.error {{ border-color: rgba(138,90,90,0.4); background: rgba(138,90,90,0.08); color: #a07070; }}
    .status-box.success {{ border-color: rgba(90,122,106,0.4); background: rgba(90,122,106,0.08); color: #7a9a8a; }}

    /* ── Process Panel ── */
    .process-panel {{
      display: none;
      border: 1px solid var(--border-light);
      border-radius: var(--radius);
      background: #fffefa;
      padding: 14px;
      gap: 10px;
    }}
    .process-panel.visible {{ display: grid; animation: field-in 240ms ease-out; }}
    .process-panel {{ position: relative; }}

    .process-head {{
      display: flex;
      justify-content: space-between;
      gap: 12px;
      color: var(--muted);
      font-size: 0.82rem;
    }}
    .process-time {{
      flex: 0 0 auto;
      color: var(--accent);
      font-family: var(--mono);
      font-size: 0.74rem;
    }}

    .process-steps {{ display: grid; gap: 8px; }}
    .process-feed {{
      display: grid;
      gap: 6px;
      max-height: 170px;
      overflow: auto;
      padding-right: 3px;
    }}
    .process-feed-item {{
      border-left: 2px solid var(--accent);
      padding: 5px 0 5px 9px;
      color: var(--muted);
      font-size: 0.78rem;
      line-height: 1.35;
      background: #faf9f5;
    }}
    .process-feed-item.warn {{ border-left-color: var(--danger); }}

    .tech-details {{
      border-top: 1px dashed var(--border);
      padding-top: 8px;
      color: var(--muted-2);
      font-family: var(--mono);
      font-size: 0.72rem;
    }}
    .tech-details summary {{ cursor: pointer; color: var(--muted); }}
    .tech-log {{
      white-space: pre-wrap;
      margin: 6px 0 0;
      max-height: 150px;
      overflow: auto;
    }}

    .process-step {{
      display: grid;
      grid-template-columns: auto 1fr;
      align-items: center;
      gap: 9px;
      color: var(--muted-2);
      font-size: 0.8rem;
    }}
    .process-dot {{
      width: 8px;
      height: 8px;
      border: 1px solid var(--border-light);
      background: var(--bg-3);
      border-radius: 50%;
    }}
    .process-step.active {{ color: var(--fg); font-weight: 600; }}
    .process-step.active .process-dot {{
      border-color: var(--accent);
      background: var(--accent);
      animation: pulse-dot 1.4s ease-in-out infinite;
    }}
    .process-step.done {{ color: var(--ok); }}
    .process-step.done .process-dot {{
      border-color: var(--ok);
      background: var(--ok);
    }}
    .process-panel.working .process-head #processMessage::after {{
      content: "\u2026";
      display: inline-block;
      margin-left: 2px;
      animation: think-dots 1.2s ease-in-out infinite;
    }}
    .process-panel.working::after {{
      content: "";
      position: absolute;
      top: 0;
      left: -30%;
      width: 30%;
      height: 2px;
      border-radius: 2px;
      background: linear-gradient(90deg, transparent, var(--accent), transparent);
      opacity: 0.65;
      animation: shimmer-slide 1.5s linear infinite;
    }}
    @keyframes think-dots {{
      0%, 100% {{ opacity: 0.25; }}
      50% {{ opacity: 1; }}
    }}
    @keyframes shimmer-slide {{
      from {{ transform: translateX(0); }}
      to {{ transform: translateX(433%); }}
    }}

    /* ── Result Panel ── */
    .result-head {{
      padding: 24px 28px 18px;
      border-bottom: 1px solid var(--border);
      border-left: 4px solid var(--accent);
      background: var(--bg-2);
    }}
    .result-head h2 {{
      margin: 0 0 8px;
      font-size: 1.45rem;
      font-weight: 500;
      letter-spacing: 0;
      color: var(--fg-bright);
    }}
    .result-head p {{ margin: 0; color: var(--muted); font-size: 0.92rem; }}

    .result-title-row {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 16px;
    }}
    .result-actions {{
      display: none;
      gap: 8px;
      flex-wrap: wrap;
      justify-content: flex-end;
    }}
    body.learning-mode .result-actions {{ display: flex; }}

    .result-wrap {{
      padding: 22px 28px 28px;
      display: grid;
      gap: 14px;
    }}

    .tag-wrap {{ display: flex; flex-wrap: wrap; gap: 8px; }}
    .tag {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      border-radius: 999px;
      border: 1px solid var(--border);
      padding: 4px 10px;
      font-family: var(--mono);
      font-size: 0.72rem;
      color: var(--accent);
      background: #EEF2F7;
    }}

    .warning-box {{
      display: none;
      padding: 10px 12px;
      border-radius: var(--radius);
      border: 1px dashed rgba(138,90,90,0.4);
      color: #907070;
      background: rgba(138,90,90,0.05);
      font-size: 0.84rem;
      line-height: 1.45;
    }}
    .warning-box.visible {{ display: block; animation: field-in 240ms ease-out; }}

    .code-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }}
    .code-header span {{
      font-family: var(--mono);
      font-size: 0.72rem;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }}

    .code-section {{
      display: grid;
      gap: 10px;
    }}
    body.learning-mode .code-section {{ display: none; }}
    body.learning-mode.show-code .code-section {{ display: grid; }}

    pre {{
      margin: 0;
      padding: 14px;
      border-radius: var(--radius);
      background: var(--code-bg);
      border: 1px solid #30302e;
      color: #f5f4ed;
      font: 12px/1.6 var(--mono);
      max-height: 320px;
      overflow: auto;
    }}

    .video-card {{
      display: none;
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: #fffefa;
      padding: 10px;
    }}
    .video-card.visible {{
      display: block;
      animation: panel-up 260ms ease-out;
    }}
    .lesson-pair .video-card.visible {{
      display: flex;
      align-items: center;
    }}

    video {{
      width: 100%;
      border-radius: var(--radius);
      max-height: 520px;
      background: #141413;
    }}
    body.learning-mode video {{ max-height: 640px; }}

    .community-hub {{
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: rgba(255,255,255,0.66);
      padding: 14px;
      display: grid;
      gap: 12px;
    }}
    .community-hub-head {{
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
    }}
    .community-hub h3 {{
      margin: 0;
      font-size: 0.95rem;
      letter-spacing: 0;
    }}
    .community-hub-copy {{
      color: var(--muted);
      font-size: 0.78rem;
      line-height: 1.55;
      margin-top: 3px;
    }}
    .community-search-row {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 8px;
    }}
    .community-search-row input {{
      width: 100%;
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 9px 10px;
      background: rgba(255,255,255,0.78);
      color: var(--fg);
      font: inherit;
    }}
    .community-search-status {{
      color: var(--muted);
      font-size: 0.78rem;
      min-height: 1.25em;
    }}
    .community-search-status[data-state="success"] {{ color: var(--ok); }}
    .community-search-status[data-state="warn"] {{ color: var(--danger); }}
    .community-search-list {{
      display: grid;
      gap: 8px;
    }}
    .community-work-card {{
      border: 1px solid var(--border-light);
      border-radius: var(--radius);
      padding: 10px;
      background: rgba(255,255,255,0.54);
      display: grid;
      gap: 8px;
    }}
    .community-work-card strong {{
      color: var(--fg);
      font-size: 0.86rem;
    }}
    .community-work-prompt {{
      color: var(--muted);
      font-size: 0.78rem;
      line-height: 1.5;
    }}
    .community-work-actions {{
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }}

    .community-actions {{
      display: none;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 10px 0 2px;
      color: var(--muted);
      font-size: 0.78rem;
    }}
    .community-actions.visible {{ display: flex; }}
    .rating-row {{
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }}
    .review-panel {{
      border-top: 1px solid var(--border-light);
      padding-top: 12px;
      color: var(--muted);
      font-size: 0.82rem;
    }}
    .review-panel summary {{
      cursor: pointer;
      color: var(--fg);
      font-weight: 650;
    }}
    .review-controls {{
      display: grid;
      grid-template-columns: minmax(180px, 1fr) 140px auto;
      gap: 8px;
      margin: 12px 0;
      align-items: end;
    }}
    .review-controls input,
    .review-controls select {{
      width: 100%;
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 9px 10px;
      background: rgba(255,255,255,0.7);
      color: var(--fg);
      font: inherit;
    }}
    .review-list {{
      display: grid;
      gap: 8px;
    }}
    .review-item {{
      border: 1px solid var(--border-light);
      border-radius: var(--radius);
      padding: 10px;
      background: rgba(255,255,255,0.5);
    }}
    .review-item strong {{
      display: block;
      color: var(--fg);
      margin-bottom: 4px;
    }}
    .review-meta {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin: 8px 0;
    }}
    .review-actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }}
    @media (max-width: 720px) {{
      .community-hub-head,
      .review-controls {{
        display: grid;
      }}
      .community-search-row,
      .review-controls {{
        grid-template-columns: 1fr;
      }}
    }}

    /* ── Alignment / Script Panel ── */
    .alignment-panel {{
      display: none;
      border: 1px solid var(--border-light);
      border-radius: var(--radius);
      background: #fffefa;
      padding: 14px;
      gap: 12px;
    }}
    .alignment-panel.visible {{
      display: grid;
      grid-template-rows: auto auto minmax(0, 1fr);
      animation: panel-up 260ms ease-out;
    }}

    .alignment-head {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
    }}
    .alignment-head h3 {{
      margin: 0 0 4px;
      font-size: 0.95rem;
      font-weight: 500;
      color: var(--fg-bright);
    }}
    .alignment-summary {{
      margin: 0;
      color: var(--muted);
      font-size: 0.82rem;
      line-height: 1.45;
    }}
    .alignment-warning {{
      display: none;
      border-radius: var(--radius);
      border: 1px dashed rgba(140,120,80,0.4);
      color: #908060;
      background: rgba(140,120,80,0.06);
      padding: 9px 11px;
      font-size: 0.8rem;
      line-height: 1.45;
    }}
    .alignment-warning.visible {{ display: block; }}

    .alignment-list {{
      display: grid;
      gap: 10px;
      max-height: 360px;
      overflow: auto;
      padding-right: 2px;
    }}
    body.learning-mode .alignment-list {{ max-height: 480px; }}

    .segment-card {{
      text-align: left;
      width: 100%;
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--bg-2);
      padding: 11px 12px;
      color: var(--fg);
      cursor: pointer;
      transition: border-color var(--speed), background var(--speed);
    }}
    .segment-card:hover {{ border-color: var(--accent); }}
    .segment-card.active {{
      background: rgba(90,138,122,0.08);
      border-color: var(--accent);
    }}
    .segment-card.low-confidence {{ border-style: dashed; border-color: var(--muted-2); }}

    .segment-top {{
      display: flex;
      justify-content: space-between;
      gap: 10px;
      align-items: baseline;
      margin-bottom: 5px;
    }}
    .segment-title {{ font-weight: 500; color: var(--fg-bright); font-size: 0.88rem; }}
    .segment-time {{
      flex: 0 0 auto;
      color: var(--muted);
      font-family: var(--mono);
      font-size: 0.7rem;
    }}
    .segment-script {{
      margin: 0;
      color: var(--muted);
      line-height: 1.5;
      font-size: 0.85rem;
    }}
    .segment-intent {{
      margin-top: 6px;
      color: var(--muted-2);
      font-size: 0.76rem;
      line-height: 1.4;
    }}

    .foot {{
      margin-top: 2px;
      font-family: var(--mono);
      font-size: 0.72rem;
      color: var(--muted-2);
      text-align: right;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    .foot b {{ color: var(--accent-3); }}

    /* ── Responsive ── */
    @media (max-width: 1020px) {{
      .shell {{
        grid-template-columns: 1fr;
        width: min(720px, 94vw);
      }}
      body.learning-mode .shell {{
        grid-template-columns: 1fr;
        width: min(860px, 94vw);
      }}
      .alignment-list {{ max-height: none; }}
    }}

    @media (max-width: 720px) {{
      .row {{ grid-template-columns: 1fr; }}
      .shell {{ margin: 16px auto 24px; }}
      .form-wrap, .result-head, .result-wrap {{ padding-left: 16px; padding-right: 16px; }}
      .result-title-row {{ display: grid; }}
      .result-actions {{ justify-content: flex-start; }}
    }}

    @keyframes shell-in {{
      from {{ opacity: 0; transform: translateY(14px); }}
      to {{ opacity: 1; transform: translateY(0); }}
    }}
    @keyframes field-in {{
      from {{ opacity: 0; transform: translateY(6px); }}
      to {{ opacity: 1; transform: translateY(0); }}
    }}
    @keyframes panel-up {{
      from {{ opacity: 0; transform: translateY(6px); }}
      to {{ opacity: 1; transform: translateY(0); }}
    }}
    @keyframes pulse-dot {{
      0%, 100% {{ opacity: 0.6; }}
      50% {{ opacity: 1; }}
    }}


    /* ════════ D 夜航 2.0 覆盖层 ════════ */
    body {{
      font-size: 15px;
      transition: background 250ms ease, color 250ms ease;
    }}

    /* 顶栏 */
    .topbar {{
      position: sticky; top: 0; z-index: 30;
      display: flex; align-items: center; justify-content: space-between;
      padding: 12px 22px;
      background: color-mix(in srgb, var(--bg-2) 72%, transparent);
      backdrop-filter: blur(20px) saturate(180%);
      -webkit-backdrop-filter: blur(20px) saturate(180%);
      border-bottom: 1px solid var(--border);
    }}
    .topbar .brand {{ display: flex; align-items: center; gap: 10px; font-size: 1.02rem; color: var(--fg-bright); }}
    .topbar .ghost-btn {{ padding: 10px 18px; }}
    .brand-mark {{
      display: grid; place-items: center; width: 30px; height: 30px;
      border-radius: 9px; background: var(--accent); color: #fffdf8;
      font-size: 1.05rem; line-height: 1; box-shadow: var(--shadow-sm);
    }}

    /* 按钮通用：手写信 + 按压反馈 */
    .btn, .tiny-btn, .ghost-btn, .go {{ font-family: inherit; }}
    .btn {{ text-transform: none; letter-spacing: 0.04em; border-radius: 12px; }}
    .tiny-btn {{ border-radius: 10px; }}
    .ghost-btn {{ background: transparent; white-space: nowrap; }}
    .ghost-btn:hover {{ background: var(--bg-3); }}
    .btn:active, .tiny-btn:active, .ghost-btn:active, .go:active {{ transform: scale(0.97); }}
    :focus-visible {{ outline: none; box-shadow: 0 0 0 3px var(--accent-tint), 0 0 0 1.5px var(--accent-2); }}
    input:focus, select:focus, textarea:focus {{
      border-color: var(--accent-2);
      box-shadow: 0 0 0 3px var(--accent-tint);
      background: var(--bg-card, var(--bg-2));
    }}
    input, select, textarea {{ background: var(--bg-2); border-radius: 12px; }}
    ::placeholder {{ color: var(--muted); opacity: 1; }}

    label {{
      text-transform: none; font-family: inherit;
      font-size: 0.87rem; color: var(--muted); letter-spacing: 0;
    }}

    .panel {{ border-radius: var(--radius-lg); box-shadow: var(--shadow-sm); }}
    .shell > .panel, .result-wrap, .lesson-pair, .rpane, .code-section {{ min-width: 0; }}

    .tag, .provider-pill {{
      background: var(--accent-tint); color: var(--accent-2);
      border-color: transparent; font-family: var(--mono); font-size: 0.72rem;
    }}

    .status-box {{ background: var(--bg-2); }}
    .status-box.error {{ background: rgba(207, 122, 95, 0.12); color: var(--danger); }}
    .status-box.success {{ background: rgba(111, 174, 138, 0.12); color: var(--ok); }}

    /* ── 落地舞台（landing）── */
    body.landing .bench {{ display: none; }}
    body:not(.landing) .stage {{ display: none; }}
    /* G1: 继续上次入口（复用 ghost-btn / landing 动效） */
    .resume-entry {{
      margin: 30px auto 0; display: flex; flex-direction: column; align-items: center; gap: 8px;
      animation: stage-rise 560ms var(--ease-soft) 320ms both;
    }}
    .resume-entry[hidden] {{ display: none; }}
    .resume-entry .ghost-btn {{ padding: 12px 24px; font-size: 0.95rem; }}
    .resume-entry-hint {{ font-size: 0.8rem; color: var(--muted); }}
    .stage {{ max-width: 780px; margin: 0 auto; padding: 9vh 24px 70px; text-align: center; }}
    .kicker {{
      font-size: 0.82rem; letter-spacing: 0.2em; color: var(--accent-2);
      animation: stage-rise var(--speed) ease-out both; animation-duration: 560ms;
      animation-timing-function: var(--ease-soft);
    }}
    .stage h1 {{
      margin-top: 14px;
      font-size: clamp(1.9rem, 4.6vw, 2.9rem);
      font-weight: 600; line-height: 1.22; letter-spacing: -0.015em;
      color: var(--fg-bright);
      animation: stage-rise 560ms var(--ease-soft) 80ms both;
    }}
    .stage-sub {{
      margin: 14px auto 0; max-width: 34em; color: var(--muted);
      animation: stage-rise 560ms var(--ease-soft) 160ms both;
    }}
    @keyframes stage-rise {{
      from {{ opacity: 0; transform: translateY(14px); }}
      to {{ opacity: 1; transform: translateY(0); }}
    }}
    .ask {{
      margin: 34px auto 0; max-width: 680px;
      background: var(--bg-2); border: 1px solid var(--border);
      border-radius: 20px; box-shadow: var(--shadow-md);
      padding: 16px 16px 12px; text-align: left;
      transition: border-color var(--speed) ease, box-shadow var(--speed) ease;
      animation: stage-rise 560ms var(--ease-soft) 240ms both;
    }}
    .ask:focus-within {{ border-color: var(--accent-2); box-shadow: 0 0 0 3px var(--accent-tint), var(--shadow-md); }}
    .ask textarea {{
      width: 100%; border: none; background: transparent; color: var(--fg);
      font: inherit; line-height: 1.6; min-height: 84px; resize: none; outline: none;
      box-shadow: none;
    }}
    .ask textarea:focus {{ box-shadow: none; border: none; }}
    .ask-foot {{ display: flex; justify-content: space-between; align-items: center; margin-top: 6px; }}
    .ask-hint {{ font-size: 0.76rem; color: var(--muted); padding-left: 4px; }}
    .stage-warn {{ margin: 10px 4px 0; font-size: 0.82rem; color: var(--danger); text-align: left; }}
    .go {{
      display: inline-flex; align-items: center; gap: 8px;
      padding: 10px 22px; font-size: 0.95rem; letter-spacing: 0.04em;
      color: #fffdf8; background: var(--accent); border-radius: 12px;
      box-shadow: 0 6px 18px color-mix(in srgb, var(--accent) 30%, transparent);
    }}
    .go:hover {{ background: color-mix(in srgb, var(--accent) 92%, black); }}

    .ex-head {{ margin: 40px 0 14px; font-size: 0.84rem; color: var(--muted); }}
    .examples {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }}
    .ex {{
      text-align: left; background: var(--bg-2); border: 1px solid var(--border);
      border-radius: 14px; padding: 14px 16px; color: var(--muted);
      font: inherit; line-height: 1.55;
      transition: border-color var(--speed) ease, box-shadow var(--speed) ease,
                  transform var(--speed) var(--ease-out);
      animation: stage-rise 560ms var(--ease-soft) both;
    }}
    .ex:nth-of-type(1) {{ animation-delay: 380ms; }}
    .ex:nth-of-type(2) {{ animation-delay: 440ms; }}
    .ex:nth-of-type(3) {{ animation-delay: 500ms; }}
    .ex:hover {{ border-color: var(--border-light); box-shadow: var(--shadow-sm); transform: translateY(-2px); }}
    .ex .kind {{ display: block; font-size: 0.76rem; color: var(--accent-2); margin-bottom: 6px; }}
    .ex .txt {{
      font-size: 0.86rem; display: -webkit-box;
      -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
    }}

    .works-head {{ margin: 46px 0 14px; font-size: 0.84rem; color: var(--muted); }}
    .works {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }}
    .thumb {{
      position: relative; aspect-ratio: 16 / 10; border-radius: 12px; overflow: hidden;
      border: 1px solid var(--border); text-align: left; padding: 0;
      background: var(--bg-3);
    }}
    .thumb .art {{
      position: absolute; inset: 0; display: grid; place-items: center;
      font-size: 1.6rem; color: rgba(255, 255, 255, 0.9);
      transition: transform 250ms var(--ease-out);
    }}
    .thumb:hover .art {{ transform: scale(1.06); }}
    .thumb .dur {{
      position: absolute; right: 6px; bottom: 6px;
      font-size: 0.68rem; color: #fff; background: rgba(0, 0, 0, 0.55);
      padding: 1px 7px; border-radius: 999px;
    }}
    .thumb .cap {{
      position: absolute; left: 0; right: 0; bottom: 0;
      padding: 20px 62px 7px 10px; font-size: 0.76rem; color: #fff; text-align: left;
      background: linear-gradient(transparent, rgba(0, 0, 0, 0.65));
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}

    /* ── 工作台（bench）── */
    .bench .advanced {{
      border: 1px solid var(--border); border-radius: 12px;
      background: color-mix(in srgb, var(--bg) 40%, var(--bg-2));
      overflow: hidden;
    }}
    .bench .advanced summary {{
      list-style: none; cursor: pointer; user-select: none;
      padding: 11px 15px; font-size: 0.87rem; color: var(--muted);
      display: flex; align-items: center; gap: 8px;
    }}
    .bench .advanced summary::-webkit-details-marker {{ display: none; }}
    .bench .advanced summary:hover {{ color: var(--fg); }}
    .chevron {{ transition: transform var(--speed) var(--ease-drawer); font-size: 0.7rem; }}
    .advanced[open] .chevron {{ transform: rotate(90deg); }}
    .advanced-body {{ padding: 4px 15px 16px; display: grid; gap: 14px; }}
    .advanced-body .field, .advanced-body .row {{ animation: none; }}

    /* 右栏 tabs */
    .rtabs {{
      display: flex; gap: 4px; padding: 12px 16px 0;
      border-bottom: 1px solid var(--border);
    }}
    .rtab {{
      padding: 8px 16px 10px; font-size: 0.9rem; color: var(--muted);
      background: transparent; border: none; border-radius: 10px 10px 0 0;
      position: relative; font-family: inherit;
    }}
    .rtab::after {{
      content: ''; position: absolute; left: 14px; right: 14px; bottom: 0;
      height: 2px; border-radius: 2px; background: transparent;
      transition: background var(--speed) var(--ease-out);
    }}
    .rtab[aria-selected="true"] {{ color: var(--fg-bright); }}
    .rtab[aria-selected="true"]::after {{ background: var(--accent-2); }}
    .rtab:hover {{ color: var(--fg); }}
    .rpane {{ display: none; }}
    .rpane.active {{ display: block; }}
    .lesson-pair {{ display: block; }}
    body.learning-mode .lesson-pair {{ display: block; }}
    body.learning-mode .code-section {{ display: grid; }}
    .video-card video {{ width: 100%; border-radius: 14px; background: var(--code-bg); }}
    .video-actions {{ display: flex; justify-content: flex-end; margin-bottom: 10px; }}
    .video-empty {{
      border-radius: 14px; padding: 40px 24px;
      background:
        radial-gradient(120% 90% at 50% 0%, var(--accent-tint), transparent 60%),
        color-mix(in srgb, var(--bg) 55%, var(--bg-2));
      border: 1px dashed var(--border-light);
      display: grid; place-items: center; gap: 10px; text-align: center;
      color: var(--muted);
    }}
    .video-empty b {{ color: var(--fg); font-weight: 600; }}
    .video-empty small {{ max-width: 36ch; }}
    .play-dot {{
      width: 50px; height: 50px; border-radius: 50%;
      display: grid; place-items: center;
      background: var(--bg-2); color: var(--accent-2);
      box-shadow: var(--shadow-md); font-size: 1.05rem; padding-left: 3px;
    }}

    .foot {{ font-size: 0.75rem; color: var(--muted); }}

    /* 旧 CSS 硬编码浅色背景的暗色修复 */
    .vision-drop-zone {{
      background: color-mix(in srgb, var(--bg) 50%, var(--bg-2));
      border: 1px dashed var(--border-light); color: var(--muted);
    }}
    .vision-drop-zone.drag-over {{ background: var(--accent-tint); border-color: var(--accent-2); }}
    .vision-confirm-card {{ background: var(--bg-2); border-color: var(--border-light); }}
    .prompt-preview {{ background: var(--bg-2); border-color: var(--border-light); color: var(--fg); }}
    .rich-text code {{ background: var(--accent-tint); border-color: transparent; color: var(--accent-2); }}
    .process-panel {{ background: var(--bg-2); border-color: var(--border); color: var(--fg); }}
    .process-feed-item {{ background: transparent; color: var(--muted-2); }}
    .process-feed {{ background: transparent; }}
    .video-card {{ background: var(--code-bg); border-color: var(--border); }}
    .alignment-panel {{ background: var(--bg-2); border-color: var(--border); }}
    .tech-details, .tech-log {{ background: transparent; color: var(--muted); }}
    .warning-box {{ background: var(--accent-tint); border-color: var(--border-light); color: var(--fg); }}
    .community-hub {{ background: var(--bg-2); border-color: var(--border); }}
    .community-search-row input {{ background: var(--bg); border-color: var(--border); }}
    .community-work-card {{ background: var(--bg-3); border-color: var(--border); }}
    .community-search-status, .community-actions {{ background: transparent; color: var(--muted); }}
    .review-controls select {{ background: var(--bg-2); }}
    .review-controls input {{ background: var(--bg); }}
    .review-item {{ background: var(--bg-3); border-color: var(--border); }}
    .alignment-warning {{ background: var(--accent-tint); border-color: var(--border-light); color: var(--fg); }}

    /* 滚动条：MD3 极细 */
    ::-webkit-scrollbar {{ width: 6px; height: 6px; }}
    ::-webkit-scrollbar-track {{ background: transparent; }}
    ::-webkit-scrollbar-thumb {{ background: var(--border-light); border-radius: 999px; }}
    ::-webkit-scrollbar-thumb:hover {{ background: var(--muted); }}

    @media (max-width: 960px) {{
      .stage {{ padding: 6vh 18px 60px; }}
      .examples {{ grid-template-columns: 1fr; }}
      .works {{ grid-template-columns: repeat(2, 1fr); }}
      .video-actions .ghost-btn {{ padding: 12px 20px; min-height: 44px; }}
      .topbar .ghost-btn {{ padding: 10px 16px; min-height: 44px; }}
    }}
    @media (prefers-reduced-motion: reduce) {{
      * {{ animation-duration: 0.2s !important; transition-duration: 0.2s !important; }}
      .process-panel.working::after, .process-panel.working .process-head #processMessage::after {{ animation: none !important; }}
      .stage h1, .stage-sub, .kicker, .ask, .ex {{ transform: none !important; }}
    }}
  </style>
</head>
<body class="landing">
  <header class="topbar">
    <div class="brand"><span class="brand-mark">A</span>Aegis</div>
    <nav>
      <a class="ghost-btn" href="/instant-svg/" style="text-decoration: none; display: inline-flex; align-items: center;">Instant SVG</a>
      <button id="themeBtn" class="ghost-btn" type="button">☀︎ 亮色模式</button>
    </nav>
  </header>

  <section class="stage" id="stage">
    <div class="kicker">AI 经济学教学动画</div>
    <h1>把讲不透的概念，<br />变成看得见的动画。</h1>
    <p class="stage-sub">输入一个经济学问题，Aegis 为你生成一段讲解动画和逐段同步的讲稿。打开就能用，不需要配置任何环境。</p>

    <div class="ask">
      <textarea id="stagePrompt" rows="3" placeholder="描述你想讲清楚的概念，例如：为什么对奢侈品征税，负担反而可能落在工人身上？用供求图演示税收归宿。"></textarea>
      <div class="ask-foot">
        <span class="ask-hint">⏎ 直接生成 · Shift+⏎ 换行</span>
        <button id="stageGo" class="go" type="button"><span>生成动画</span></button>
      </div>
      <p class="stage-warn" id="stageWarn" hidden>请先输入要讲的概念。</p>
    </div>

    <div class="ex-head">试试这些 —— 点一下直接开始</div>
    <div class="examples">
      <button class="ex" type="button" data-p="用供求图动态演示：为什么对奢侈品征税，税负最终落在谁头上？给出关键结论。">
        <span class="kind">◈ 动态演示</span>
        <span class="txt">用供求图动态演示：为什么对奢侈品征税，税负最终落在谁头上？给出关键结论。</span>
      </button>
      <button class="ex" type="button" data-p="逐步推导拉弗曲线为什么是倒 U 形，每推一步画出对应的图形变化。">
        <span class="kind">◈ 步骤拆解</span>
        <span class="txt">逐步推导拉弗曲线为什么是倒 U 形，每推一步画出对应的图形变化。</span>
      </button>
      <button class="ex" type="button" data-p="对比完全竞争和垄断下的消费者剩余，用并排的面积图展示两者的差异。">
        <span class="kind">◈ 对比</span>
        <span class="txt">对比完全竞争和垄断下的消费者剩余，用并排的面积图展示两者的差异。</span>
      </button>
    </div>

    <div id="resumeEntry" class="resume-entry" hidden>
      <button id="resumeWorkBtn" class="ghost-btn" type="button">↺ 继续上次 · <span id="resumeWorkLabel"></span></button>
      <span class="resume-entry-hint">恢复上次生成的视频与讲稿代码</span>
    </div>

    <div class="works-head">热门教学话题 —— 点一下，直接生成</div>
    <div class="works">
      <button class="thumb" type="button" data-q="税收楔子">
        <span class="art" style="background:linear-gradient(135deg,#2b4a6f,#4a8ed6)">📊</span>
        <span class="dur">03:12</span><span class="cap">税收楔子如何挤出消费者剩余</span>
      </button>
      <button class="thumb" type="button" data-q="拉弗曲线">
        <span class="art" style="background:linear-gradient(135deg,#5a3a6f,#a86fd6)">📈</span>
        <span class="dur">02:40</span><span class="cap">拉弗曲线为什么是倒 U 形</span>
      </button>
      <button class="thumb" type="button" data-q="埃奇沃斯盒">
        <span class="art" style="background:linear-gradient(135deg,#2f5a4a,#5aba8a)">⚖️</span>
        <span class="dur">04:05</span><span class="cap">埃奇沃斯盒：交换的效率</span>
      </button>
      <button class="thumb" type="button" data-q="货币政策">
        <span class="art" style="background:linear-gradient(135deg,#6f4a2b,#d69a5a)">🏦</span>
        <span class="dur">02:58</span><span class="cap">货币政策如何传导到物价</span>
      </button>
    </div>
  </section>

  <div class="bench">
  <main class="shell">
    <section class="panel">
      <form id="generate-form" class="form-wrap">
        <div class="field">
          <label for="prompt">你要讲清楚的问题 <span class="help" id="promptCounter">0 / 2000</span></label>
          <textarea id="prompt" name="prompt" maxlength="2000" placeholder="描述你想讲清楚的概念、题目或现象。太长的背景资料会拖慢生成，建议一次聚焦一个概念。"></textarea>
          <div id="promptPreview" class="prompt-preview">
            <span class="prompt-preview-label">公式预览</span>
            <div id="promptPreviewContent" class="rich-text"></div>
          </div>
        </div>

        <div class="field"{vision_hidden_attr}>
          <label for="visionImageInput">上传图片让 AI 先理解</label>
          <div id="visionDropZone" class="vision-drop-zone">
            <input id="visionImageInput" name="visionImageInput" type="file" accept="image/png,image/jpeg,image/webp,image/*" />
            <div class="help">支持上传、截图粘贴、拖拽；手机浏览器可选择拍照或相册。图片会先转成中文理解卡片，确认后再生成动画。</div>
          </div>
          <div id="visionConfirmCard" class="vision-confirm-card">
            <strong>是否按这个方向可视化？</strong>
            <div id="visionAnalysisText" class="vision-analysis-text"></div>
            <details class="vision-details">
              <summary>展开 AI 判断依据</summary>
              <pre id="visionAuditText"></pre>
            </details>
            <div class="vision-confirm-actions">
              <button id="visionUseBtn" class="tiny-btn" type="button">使用这个方向</button>
              <button id="visionReuploadBtn" class="tiny-btn" type="button">重新选择图片</button>
            </div>
          </div>
        </div>

        <button id="submitBtn" class="btn" type="submit">生成动画</button>

        <details class="advanced">
          <summary><span class="chevron">▶</span>高级设置<span class="help" style="margin-left:4px">模型服务、API Key、渲染参数</span></summary>
          <div class="advanced-body">
        <div class="field">
          <label for="provider">模型服务</label>
          <select id="provider" name="provider"></select>
          <div class="provider-meta">
            <span id="providerRegion" class="provider-pill">-</span>
            <span id="providerProtocol" class="provider-pill">-</span>
            <a id="providerDoc" class="provider-doc hidden" href="#" target="_blank" rel="noreferrer">文档</a>
          </div>
          <div id="providerHelp" class="help">支持智谱、OpenAI-Compatible、本地 Codex 代理、MiniMax Token/Coding Plan。</div>
        </div>

        <div id="apiKeyField" class="field">
          <label id="apiKeyLabel" for="apiKey">API Key</label>
          <div class="key-row">
            <input id="apiKey" name="apiKey" type="password" placeholder="输入你自己的 API Key" />
            <button id="toggleKey" class="tiny-btn" type="button">显示</button>
          </div>
          <div id="apiKeyHelp" class="help">Key 仅用于本次请求，不写入仓库；本地代理如果不需要鉴权可以留空。</div>
        </div>

        <div class="row">
          <div class="field">
            <label for="model">模型</label>
            <input id="model" name="model" value="{DEFAULT_MODEL}" />
          </div>
          <div class="field">
            <label for="sceneName">场景类名</label>
            <input id="sceneName" name="sceneName" value="GeneratedScene" />
          </div>
        </div>

        <div class="row">
          <div class="field">
            <label for="temperature">Temperature (0-1)</label>
            <input id="temperature" name="temperature" type="number" min="0" max="1" step="0.1" value="0.2" />
          </div>
          <div id="baseUrlField" class="field">
            <label for="baseUrl">Base URL</label>
            <input id="baseUrl" name="baseUrl" value="{DEFAULT_ZHIPU_ENDPOINT}" />
            <div class="help">填根地址即可；如果粘贴 /chat/completions 或 /messages，后端会自动规范化。</div>
          </div>
        </div>

        <div class="field">
          <label for="renderQuality">视频清晰度</label>
          <select id="renderQuality" name="renderQuality">
            <option value="l">低 · 480p（最快）</option>
            <option value="m" selected>中 · 720p（推荐）</option>
            <option value="h">高 · 1080p（最慢）</option>
          </select>
        </div>

        <label class="check-row" for="noRender">
          <input id="noRender" name="noRender" type="checkbox" />
          只生成代码，不渲染视频（调试模式）
        </label>

          </div>
        </details>
        <div id="processPanel" class="process-panel">
          <div class="process-head">
            <span id="processMessage">正在准备任务...</span>
            <span id="processTime" class="process-time">0s</span>
          </div>
          <div class="process-steps">
            <div class="process-step" data-stage="0"><span class="process-dot"></span><span>生成 Manim 教学代码</span></div>
            <div class="process-step" data-stage="1"><span class="process-dot"></span><span>渲染动画并检查兼容性</span></div>
            <div class="process-step" data-stage="2"><span class="process-dot"></span><span>失败时自动带错误重写代码</span></div>
            <div class="process-step" data-stage="3"><span class="process-dot"></span><span>生成同步讲稿，可在视频完成后增强对齐</span></div>
          </div>
          <div id="processFeed" class="process-feed"></div>
          <details id="techDetails" class="tech-details">
            <summary>技术细节</summary>
            <pre id="techLog" class="tech-log"></pre>
          </details>
        </div>
        <div id="statusBox" class="status-box">等待输入...</div>
      </form>
    </section>

    <section class="panel">
      <header class="result-head">
        <div class="result-title-row">
          <div>
            <h2>动画与讲稿</h2>
            <p>生成后会优先展示视频、同步讲稿和必要的诊断信息。</p>
          </div>
          <div class="result-actions">
            <button id="editAgainBtn" class="ghost-btn" type="button">返回编辑</button>
            <button id="toggleCodeBtn" class="ghost-btn" type="button">查看代码</button>
          </div>
        </div>
      </header>

      <div class="result-wrap">
        <div class="tag-wrap">
          <span id="sceneTag" class="tag">Scene: -</span>
          <span id="fileTag" class="tag">File: -</span>
          <span id="requestTag" class="tag">Req: -</span>
          <span class="tag">Version: {APP_VERSION}</span>
        </div>

        <div id="warningBox" class="warning-box"></div>

        <section class="code-section">
          <div class="code-header">
            <span>生成的 Manim 代码</span>
            <button id="copyCodeBtn" class="ghost-btn" type="button">复制代码</button>
          </div>

          <pre id="codeOutput"># 生成的 Manim 代码会显示在这里</pre>
        </section>

        <nav class="rtabs" role="tablist">
          <button class="rtab" type="button" data-pane="pane-video" aria-selected="true">视频</button>
          <button class="rtab" type="button" data-pane="pane-works" aria-selected="false">作品仓库</button>
          <button class="rtab" type="button" data-pane="pane-script" aria-selected="false">同步讲稿</button>
          <button class="rtab" type="button" data-pane="pane-review" aria-selected="false">审阅</button>
        </nav>
        <div class="lesson-pair">
          <div class="rpane active" id="pane-video">
          <div id="videoEmpty" class="video-empty">
            <div class="play-dot">▶</div>
            <b>生成后，视频会出现在这里</b>
            <small>通常需要 45–120 秒。左侧点「生成动画」开始。</small>
          </div>
          <div class="video-actions"><button id="downloadVideoBtn" class="ghost-btn" type="button" style="display: none;">⤓ 下载视频</button></div>
          <div id="videoCard" class="video-card">
            <video id="videoPlayer" controls preload="metadata"></video>
          </div>
          </div>
          <div class="rpane" id="pane-works">
          <section id="communityHub" class="community-hub">
            <div class="community-hub-head">
              <div>
                <h3>作品仓库</h3>
                <div class="community-hub-copy">先查已有高分或精选作品；生成完成后可以提交候选，公开作品可复用、评分和再审阅。</div>
              </div>
              <span class="tag">公开作品优先复用</span>
            </div>
            <div class="community-search-row">
              <input id="communitySearchInput" type="search" placeholder="搜索仓库：如 Slutsky 补偿、税收归宿、Edgeworth 盒" autocomplete="off" />
              <button id="communitySearchBtn" class="ghost-btn" type="button">搜索仓库</button>
            </div>
            <div id="communitySearchStatus" class="community-search-status">输入题目后可以先查找已有作品；生成完成后可提交入库审阅。</div>
            <div id="communitySearchList" class="community-search-list"></div>
          </section>

          <div id="communityActions" class="community-actions">
            <span id="communitySource">社区作品状态</span>
            <div class="rating-row">
              <button id="publishWorkBtn" class="ghost-btn" type="button">提交入库审阅</button>
              <button class="ghost-btn rating-btn" type="button" data-rating="5">5分</button>
              <button class="ghost-btn rating-btn" type="button" data-rating="4">4分</button>
              <button class="ghost-btn rating-btn" type="button" data-rating="3">3分</button>
              <button class="ghost-btn rating-btn" type="button" data-rating="2">2分</button>
              <button class="ghost-btn rating-btn" type="button" data-rating="1">1分</button>
            </div>
          </div>
          </div>
          <div class="rpane" id="pane-script">
          <section id="alignmentPanel" class="alignment-panel">
            <div class="alignment-head">
              <div>
                <h3>同步讲稿</h3>
                <div id="alignmentSummary" class="alignment-summary">等待渲染完成后生成段落对齐。</div>
              </div>
              <button id="realignBtn" class="ghost-btn" type="button" disabled>重新对齐讲稿</button>
            </div>
            <div id="alignmentWarning" class="alignment-warning"></div>
            <div id="alignmentList" class="alignment-list"></div>
          </section>
          </div>
          <div class="rpane" id="pane-review">
          <details id="reviewPanel" class="review-panel">
            <summary>管理员审阅队列 · 候选仓库审阅</summary>
            <div class="review-controls">
              <input id="reviewTokenInput" type="password" placeholder="审阅 Token" autocomplete="off" />
              <select id="reviewStatusSelect">
                <option value="candidate">候选</option>
                <option value="quarantine">观察区</option>
                <option value="hidden,rejected">隐藏/拒绝</option>
              </select>
              <button id="loadReviewQueueBtn" class="ghost-btn" type="button">刷新队列</button>
            </div>
            <div id="reviewQueueStatus">输入审阅 Token 后刷新候选队列。</div>
            <div id="reviewQueueList" class="review-list"></div>
          </details>
          </div>
        </div>
        </div>

        <div class="foot">诊断入口：<b>/api/health</b> 与 <b>/api/bugs/recent?limit=20</b></div>
      </div>
    </section>
  </main>
  </div>

  <script>
    const PROVIDER_CONFIG = {provider_config_json};
    const PROVIDERS = PROVIDER_CONFIG.providers || {{}};
    const REGION_LABELS = PROVIDER_CONFIG.regionLabels || {{}};
    const form = document.getElementById("generate-form");
    const submitBtn = document.getElementById("submitBtn");
    const statusBox = document.getElementById("statusBox");
    const codeOutput = document.getElementById("codeOutput");
    const sceneTag = document.getElementById("sceneTag");
    const fileTag = document.getElementById("fileTag");
    const requestTag = document.getElementById("requestTag");
    const videoCard = document.getElementById("videoCard");
    const videoPlayer = document.getElementById("videoPlayer");
    const toggleKey = document.getElementById("toggleKey");
    const apiKeyInput = document.getElementById("apiKey");
    const apiKeyField = document.getElementById("apiKeyField");
    const warningBox = document.getElementById("warningBox");
    const copyCodeBtn = document.getElementById("copyCodeBtn");
    const editAgainBtn = document.getElementById("editAgainBtn");
    const toggleCodeBtn = document.getElementById("toggleCodeBtn");
    const providerSelect = document.getElementById("provider");
    const providerRegion = document.getElementById("providerRegion");
    const providerProtocol = document.getElementById("providerProtocol");
    const providerDoc = document.getElementById("providerDoc");
    const providerHelp = document.getElementById("providerHelp");
    const apiKeyLabel = document.getElementById("apiKeyLabel");
    const apiKeyHelp = document.getElementById("apiKeyHelp");
    const modelInput = document.getElementById("model");
    const baseUrlInput = document.getElementById("baseUrl");
    const baseUrlField = document.getElementById("baseUrlField");
    const processPanel = document.getElementById("processPanel");
    const processMessage = document.getElementById("processMessage");
    const processTime = document.getElementById("processTime");
    const processSteps = Array.from(document.querySelectorAll(".process-step"));
    const processFeed = document.getElementById("processFeed");
    const techLog = document.getElementById("techLog");
    const alignmentPanel = document.getElementById("alignmentPanel");
    const alignmentSummary = document.getElementById("alignmentSummary");
    const alignmentWarning = document.getElementById("alignmentWarning");
    const alignmentList = document.getElementById("alignmentList");
    const realignBtn = document.getElementById("realignBtn");
    const promptInput = document.getElementById("prompt");
    const promptPreview = document.getElementById("promptPreview");
    const promptPreviewContent = document.getElementById("promptPreviewContent");
    const communityActions = document.getElementById("communityActions");
    const communitySource = document.getElementById("communitySource");
    const communitySearchInput = document.getElementById("communitySearchInput");
    const communitySearchBtn = document.getElementById("communitySearchBtn");
    const communitySearchStatus = document.getElementById("communitySearchStatus");
    const communitySearchList = document.getElementById("communitySearchList");
    const publishWorkBtn = document.getElementById("publishWorkBtn");
    const ratingButtons = Array.from(document.querySelectorAll(".rating-btn"));
    const reviewTokenInput = document.getElementById("reviewTokenInput");
    const reviewStatusSelect = document.getElementById("reviewStatusSelect");
    const loadReviewQueueBtn = document.getElementById("loadReviewQueueBtn");
    const reviewQueueStatus = document.getElementById("reviewQueueStatus");
    const reviewQueueList = document.getElementById("reviewQueueList");
    const visionImageInput = document.getElementById("visionImageInput");
    const visionDropZone = document.getElementById("visionDropZone");
    const visionConfirmCard = document.getElementById("visionConfirmCard");
    const visionAnalysisText = document.getElementById("visionAnalysisText");
    const visionAuditText = document.getElementById("visionAuditText");
    const visionUseBtn = document.getElementById("visionUseBtn");
    const visionReuploadBtn = document.getElementById("visionReuploadBtn");

    let currentAlignment = null;
    let latestPrompt = "";
    let latestCode = "";
    let latestSceneName = "GeneratedScene";
    let latestProviderPayload = null;
    let latestVideoUrl = "";
    let latestRenderJobId = "";
    let communityWorkId = "";
    let processStartedAt = 0;
    let processTimer = null;
    let visionSuggestedPrompt = "";

    function safeStorageGet(key) {{
      try {{ return window.localStorage.getItem(key); }} catch (e) {{ return null; }}
    }}
    function safeStorageSet(key, value) {{
      try {{ window.localStorage.setItem(key, value); }} catch (e) {{}}
    }}

    // ── Render backend warm-up ──
    // Render free tier spins down after 15 min of inactivity. When the page loads,
    // we fire a lightweight request in the background so the instance is likely
    // already awake by the time the user clicks "GENERATE & RENDER".
    // G2: 失败后指数退避（首败 30s，逐次翻倍，封顶 5 分钟）；成功后重置退避，
    // 并以 5 分钟健康间隔保活，避免固定间隔刷新 502。
    (function warmUpRenderBackend() {{
      const WARMUP_URL = "/api/render/health";
      const FIRST_FAILURE_BACKOFF_MS = 30000;
      const MAX_BACKOFF_MS = 300000;
      const HEALTHY_PING_INTERVAL_MS = 300000;
      let failureBackoffMs = FIRST_FAILURE_BACKOFF_MS;
      function scheduleNextPing(succeeded) {{
        let delay;
        if (succeeded) {{
          failureBackoffMs = FIRST_FAILURE_BACKOFF_MS;
          delay = HEALTHY_PING_INTERVAL_MS;
        }} else {{
          delay = failureBackoffMs;
          failureBackoffMs = Math.min(failureBackoffMs * 2, MAX_BACKOFF_MS);
        }}
        window.setTimeout(ping, delay);
      }}
      function ping() {{
        // Use a short timeout so it doesn't block anything
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), 8000);
        fetch(WARMUP_URL, {{ method: "GET", signal: controller.signal }})
          .then((response) => scheduleNextPing(response.ok))
          .catch(() => scheduleNextPing(false))
          .finally(() => clearTimeout(timeoutId));
      }}
      ping();
    }})();

    function groupProviderIds() {{
      const groups = {{}};
      Object.entries(PROVIDERS).forEach(([id, preset]) => {{
        const region = preset.region || "custom";
        if (!groups[region]) groups[region] = [];
        groups[region].push(id);
      }});
      return groups;
    }}

    function renderProviderOptions() {{
      providerSelect.replaceChildren();
      const groups = groupProviderIds();
      ["trial", "global", "cn", "coding", "local", "custom"].forEach((region) => {{
        const ids = groups[region] || [];
        if (!ids.length) return;
        const optgroup = document.createElement("optgroup");
        optgroup.label = REGION_LABELS[region] || region;
        ids.forEach((id) => {{
          const option = document.createElement("option");
          option.value = id;
          option.textContent = PROVIDERS[id].name || id;
          optgroup.appendChild(option);
        }});
        providerSelect.appendChild(optgroup);
      }});
      const providerStorageKey = PROVIDER_CONFIG.providerStorageKey || "aegis.provider";
      providerSelect.value = safeStorageGet(providerStorageKey) || PROVIDER_CONFIG.defaultProvider || "{DEFAULT_PROVIDER}";
      if (!PROVIDERS[providerSelect.value]) {{
        providerSelect.value = PROVIDER_CONFIG.defaultProvider || "{DEFAULT_PROVIDER}";
      }}
    }}

    function activePreset() {{
      return PROVIDERS[providerSelect.value] || PROVIDERS[PROVIDER_CONFIG.defaultProvider] || {{}};
    }}

    function updateProviderUI(keepModel = false) {{
      const preset = activePreset();
      providerRegion.textContent = REGION_LABELS[preset.region] || preset.region || "Provider";
      providerProtocol.textContent = preset.displayProtocol || preset.apiType || "-";
      providerDoc.href = preset.doc || "#";
      providerDoc.classList.toggle("hidden", !preset.doc);
      providerHelp.textContent = preset.description || `${{preset.name || providerSelect.value}} · ${{preset.apiType || "compatible"}} · 模型 ID 可手动改写。`;
      apiKeyLabel.textContent = `${{preset.name || "Provider"}} API Key`;
      apiKeyInput.placeholder = preset.apiKeyPlaceholder || "API Key...";
      const usesCodexCli = preset.apiType === "codex-cli";
      const serverManaged = Boolean(preset.serverManaged);
      apiKeyField.style.display = (usesCodexCli || serverManaged || preset.hideApiKey) ? "none" : "";
      baseUrlField.style.display = (usesCodexCli || serverManaged || preset.hideBaseUrl) ? "none" : "";
      modelInput.readOnly = Boolean(preset.lockModel);
      if (serverManaged) {{
        apiKeyHelp.textContent = "内测阶段由 Aegis 承担模型调用额度；页面不会接收或保存你的模型 Key。";
      }} else {{
        apiKeyHelp.textContent = preset.requiresApiKey
          ? "Key 仅用于本次请求，不落盘；如果报 401，请确认 Key 未过期且有可用额度。"
          : usesCodexCli
            ? "使用本机 codex login 登录态，不需要在页面粘贴 API Key。"
            : "这个 Provider 允许无 Key，例如本地代理；如网关要求鉴权，也可以填写。";
      }}

      const savedBaseUrl = safeStorageGet(`aegis.baseUrl.${{providerSelect.value}}`);
      baseUrlInput.value = (usesCodexCli || serverManaged) ? "" : savedBaseUrl || preset.baseURL || "";
      baseUrlInput.placeholder = preset.baseURL || "https://api.example.com/v1";

      const savedModel = safeStorageGet(`aegis.model.${{providerSelect.value}}`);
      if (!keepModel || !modelInput.value.trim()) {{
        modelInput.value = serverManaged ? preset.defaultModel || "" : savedModel || preset.defaultModel || "";
      }}
    }}

    providerSelect.addEventListener("change", () => {{
      const providerStorageKey = PROVIDER_CONFIG.providerStorageKey || "aegis.provider";
      safeStorageSet(providerStorageKey, providerSelect.value);
      updateProviderUI(false);
    }});

    function setStatus(message, type = "") {{
      statusBox.className = "status-box" + (type ? " " + type : "");
      statusBox.textContent = message;
    }}

    function friendlyError(err, fallback) {{
      const raw = err && err.message ? err.message : "";
      if (/render backend/i.test(raw)) return "作品仓库服务当前未连接（本地模式）。生成动画不受影响。";
      return raw || fallback;
    }}

    function textHasRichSyntax(text) {{
      return /(\\$\\$[\\s\\S]+?\\$\\$|\\\\\\[[\\s\\S]+?\\\\\\]|\\\\\\([\\s\\S]+?\\\\\\)|\\$[^$\\n]+\\$|\\*\\*[^*]+\\*\\*|`[^`]+`|^\\s*#{{1,4}}\\s+)/m.test(text || "");
    }}

    function isDisplayMath(token) {{
      return token.startsWith("$$") || token.startsWith("\\\\[");
    }}

    function appendMarkdownInline(target, text) {{
      const pattern = /(\\*\\*[^*]+\\*\\*|`[^`]+`)/g;
      let cursor = 0;
      let match;
      while ((match = pattern.exec(text)) !== null) {{
        if (match.index > cursor) {{
          target.appendChild(document.createTextNode(text.slice(cursor, match.index)));
        }}
        const token = match[0];
        const node = document.createElement(token.startsWith("`") ? "code" : "strong");
        node.textContent = token.slice(token.startsWith("`") ? 1 : 2, token.startsWith("`") ? -1 : -2);
        target.appendChild(node);
        cursor = pattern.lastIndex;
      }}
      if (cursor < text.length) {{
        target.appendChild(document.createTextNode(text.slice(cursor)));
      }}
    }}

    function appendRichLine(target, line) {{
      const cleaned = line.replace(/^\\s*#{{1,4}}\\s+/, "").replace(/^\\s*[-*]\\s+/, "• ");
      const mathPattern = /(\\$\\$[\\s\\S]+?\\$\\$|\\\\\\[[\\s\\S]+?\\\\\\]|\\\\\\([\\s\\S]+?\\\\\\)|\\$[^$\\n]+\\$)/g;
      let cursor = 0;
      let match;
      while ((match = mathPattern.exec(cleaned)) !== null) {{
        if (match.index > cursor) {{
          appendMarkdownInline(target, cleaned.slice(cursor, match.index));
        }}
        const token = match[0];
        const math = document.createElement(isDisplayMath(token) ? "div" : "span");
        math.className = isDisplayMath(token) ? "math-block" : "math-inline";
        math.textContent = token;
        target.appendChild(math);
        cursor = mathPattern.lastIndex;
      }}
      if (cursor < cleaned.length) {{
        appendMarkdownInline(target, cleaned.slice(cursor));
      }}
    }}

    function renderRichText(target, rawText, fallback = "") {{
      target.replaceChildren();
      target.classList.add("rich-text");
      const text = String(rawText || fallback || "").trim();
      if (!text) return;
      const lines = text.split(/\\n+/);
      lines.forEach((line, index) => {{
        if (index > 0) target.appendChild(document.createElement("br"));
        appendRichLine(target, line);
      }});
      if (window.MathJax && window.MathJax.typesetPromise) {{
        window.MathJax.typesetPromise([target]).catch(() => undefined);
      }}
    }}

    function updatePromptPreview() {{
      const text = promptInput.value || "";
      const counter = document.getElementById("promptCounter");
      if (counter) {{
        counter.textContent = text.length + " / 2000";
      }}
      if (!textHasRichSyntax(text)) {{
        promptPreview.classList.remove("visible");
        promptPreviewContent.replaceChildren();
        return;
      }}
      promptPreview.classList.add("visible");
      renderRichText(promptPreviewContent, text);
    }}

    function fileToDataUrl(file) {{
      return new Promise((resolve, reject) => {{
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ""));
        reader.onerror = () => reject(new Error("图片读取失败"));
        reader.readAsDataURL(file);
      }});
    }}

    function visionSummaryText(analysis) {{
      if (!analysis) return "";
      const parts = [];
      if (analysis.recognized_content) parts.push("识别内容：" + analysis.recognized_content);
      if (Array.isArray(analysis.key_elements) && analysis.key_elements.length) {{
        parts.push("关键元素：" + analysis.key_elements.join("、"));
      }}
      if (analysis.visualization_plan) parts.push("可视化方向：" + analysis.visualization_plan);
      if (Array.isArray(analysis.uncertainties) && analysis.uncertainties.length) {{
        parts.push("需要确认：" + analysis.uncertainties.join("；"));
      }}
      return parts.join("\\n");
    }}

    async function analyzeVisionFile(file) {{
      if (!file || !file.type || !file.type.startsWith("image/")) {{
        setStatus("请上传 PNG、JPG/JPEG 或 WebP 图片。", "error");
        return;
      }}
      if (file.size > 5 * 1024 * 1024) {{
        setStatus("图片超过 5MB，请先压缩后再上传。", "error");
        return;
      }}
      setStatus("已收到图片，正在用 AI 做中文理解...", "");
      visionSuggestedPrompt = "";
      visionConfirmCard.classList.remove("visible");
      visionAnalysisText.textContent = "";
      visionAuditText.textContent = "";
      try {{
        const imageData = await fileToDataUrl(file);
        const response = await fetch("/api/vision/analyze", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", ...await window.aegisHeaders() }},
          body: JSON.stringify({{
            imageData,
            mimeType: file.type,
            prompt: promptInput.value.trim()
          }})
        }});
        const data = await response.json();
        if (!response.ok || !data.ok) {{
          const detail = data.detail ? " | " + data.detail : "";
          throw new Error((data.error || "图片理解失败") + detail);
        }}
        visionSuggestedPrompt = String(data.suggestedPrompt || "");
        visionAnalysisText.textContent = visionSummaryText(data.analysis) || visionSuggestedPrompt || "已完成图片理解。";
        visionAuditText.textContent = JSON.stringify(data.analysis || {{}}, null, 2);
        visionConfirmCard.classList.add("visible");
        setStatus("图片理解完成。请确认是否按这个方向生成可视化。", "");
      }} catch (err) {{
        setStatus(err && err.message ? err.message : "图片理解异常", "error");
      }}
    }}

    function setProcessStage(stageIndex) {{
      processPanel.classList.add("working");
      processSteps.forEach((step, index) => {{
        step.classList.toggle("done", index < stageIndex);
        step.classList.toggle("active", index === stageIndex);
      }});
    }}

    function updateProcess() {{
      if (!processStartedAt) return;
      const elapsed = Math.floor((Date.now() - processStartedAt) / 1000);
      processTime.textContent = `${{elapsed}}s`;
      if (elapsed < 45) {{
        setProcessStage(0);
        processMessage.textContent = "模型正在把你的问题转成 Manim 场景代码。";
      }} else if (elapsed < 150) {{
        setProcessStage(1);
        processMessage.textContent = "代码已进入渲染阶段；复杂图形可能需要几分钟。";
      }} else if (elapsed < 260) {{
        setProcessStage(2);
        processMessage.textContent = "如果渲染失败，后端会把错误反馈给模型并自动重写。";
      }} else {{
        setProcessStage(3);
        processMessage.textContent = "仍在处理长任务；页面会在后端完成后更新结果。";
      }}
    }}

    function startProcess() {{
      processStartedAt = Date.now();
      processPanel.classList.add("visible");
      updateProcess();
      if (processTimer) window.clearInterval(processTimer);
      processTimer = window.setInterval(updateProcess, 1000);
      const videoEmpty = document.getElementById("videoEmpty");
      if (videoEmpty) {{
        videoEmpty.style.display = "grid";
        videoEmpty.innerHTML = '<div class="play-dot">▶</div><b>正在为你的问题生成动画…</b><small>通常需要 45–120 秒。可以切到「同步讲稿」先看大纲。</small>';
      }}
    }}

    function stopProcess() {{
      if (processTimer) {{
        window.clearInterval(processTimer);
        processTimer = null;
      }}
      processStartedAt = 0;
      processPanel.classList.remove("visible");
      processPanel.classList.remove("working");
      processSteps.forEach((step) => step.classList.remove("active", "done"));
      const videoEmpty = document.getElementById("videoEmpty");
      if (videoEmpty && !videoPlayer.getAttribute("src")) {{
        videoEmpty.style.display = "grid";
        videoEmpty.innerHTML = '<div class="play-dot">▶</div><b>生成后，视频会出现在这里</b><small>通常需要 45–120 秒。左侧点「生成动画」开始。</small>';
      }}
    }}

    function finishProcess() {{
      if (processTimer) {{
        window.clearInterval(processTimer);
        processTimer = null;
      }}
      processStartedAt = 0;
      processPanel.classList.remove("working");
      processSteps.forEach((step) => {{
        step.classList.remove("active");
        step.classList.add("done");
      }});
      processMessage.textContent = "全部步骤完成，视频可以播放了。";
      window.setTimeout(() => {{
        processPanel.classList.remove("visible");
      }}, 3000);
    }}

    function resetProcessDetails() {{
      processFeed.replaceChildren();
      techLog.textContent = "";
    }}

    function communityRaterKey() {{
      const storageKey = "aegis.community.rater";
      let key = safeStorageGet(storageKey);
      if (!key) {{
        key = "anon-" + Math.random().toString(36).slice(2) + Date.now().toString(36);
        safeStorageSet(storageKey, key);
      }}
      return key;
    }}

    function setCommunityActions(mode = "", message = "") {{
      if (!mode) {{
        communityActions.classList.remove("visible");
        communitySource.textContent = "";
        publishWorkBtn.style.display = "none";
        ratingButtons.forEach((button) => button.style.display = "none");
        return;
      }}
      communityActions.classList.add("visible");
      communitySource.textContent = message || "社区作品状态";
      publishWorkBtn.style.display = mode === "rendered" ? "" : "none";
      const canRate = Boolean(communityWorkId) && ["reused", "published", "featured"].includes(mode);
      ratingButtons.forEach((button) => button.style.display = canRate ? "" : "none");
    }}

    function setCommunitySearchStatus(message, state = "") {{
      communitySearchStatus.textContent = message || "";
      if (state) {{
        communitySearchStatus.dataset.state = state;
      }} else {{
        communitySearchStatus.removeAttribute("data-state");
      }}
    }}

    function communityMetaLabel(key) {{
      return {{
        status: "状态",
        reviewStatus: "审阅",
        qualityScore: "质量分",
        ratingAvg: "评分",
        reuseCount: "复用"
      }}[key] || key;
    }}

    function renderCommunitySearchResults(items, payload = {{}}) {{
      communitySearchList.replaceChildren();
      if (!items.length) {{
        setCommunitySearchStatus("仓库里暂时没有可直接复用的作品，将继续生成新动画。", "warn");
        return;
      }}
      setCommunitySearchStatus(`找到 ${{items.length}} 个可参考作品，优先复用高分或精选作品。`, "success");
      items.forEach((item) => {{
        const card = document.createElement("article");
        card.className = "community-work-card";

        const title = document.createElement("strong");
        title.textContent = item.title || item.prompt || "未命名作品";

        const prompt = document.createElement("div");
        prompt.className = "community-work-prompt";
        prompt.textContent = (item.prompt || "").slice(0, 180);

        const meta = document.createElement("div");
        meta.className = "review-meta";
        ["status", "reviewStatus", "qualityScore", "ratingAvg", "reuseCount"].forEach((key) => {{
          const value = item[key];
          if (value === undefined || value === null || value === "") return;
          const tag = document.createElement("span");
          tag.className = "tag";
          tag.textContent = `${{communityMetaLabel(key)}}: ${{value}}`;
          meta.appendChild(tag);
        }});

        const actions = document.createElement("div");
        actions.className = "community-work-actions";
        const reuseBtn = document.createElement("button");
        reuseBtn.type = "button";
        reuseBtn.className = "ghost-btn";
        reuseBtn.textContent = "复用这个动画";
        reuseBtn.addEventListener("click", () => applyCommunityWork(item, {{
          prompt: payload.prompt || promptInput.value.trim() || item.prompt || "",
          sceneName: payload.sceneName || latestSceneName || "GeneratedScene"
        }}));
        actions.appendChild(reuseBtn);
        const videoUrl = item.videoUrl || item.video_url || "";
        if (videoUrl) {{
          const openBtn = document.createElement("a");
          openBtn.className = "ghost-btn";
          openBtn.href = videoUrl;
          openBtn.target = "_blank";
          openBtn.rel = "noreferrer";
          openBtn.textContent = "打开视频";
          actions.appendChild(openBtn);
        }}

        card.appendChild(title);
        card.appendChild(prompt);
        card.appendChild(meta);
        card.appendChild(actions);
        communitySearchList.appendChild(card);
      }});
    }}

    async function fetchCommunityWorks(query, limit = 6) {{
      const cleanQuery = (query || "").trim();
      if (!cleanQuery) {{
        setCommunitySearchStatus("先输入题目或关键词，再搜索作品仓库。", "warn");
        return [];
      }}
      const response = await fetch("/api/community/search?q=" + encodeURIComponent(cleanQuery) + "&limit=" + limit, {{
        cache: "no-store"
      }});
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.error || "仓库搜索失败");
      return Array.isArray(data.items) ? data.items : [];
    }}

    async function searchCommunityRepository(payload = {{}}) {{
      communitySearchBtn.disabled = true;
      let backendUnavailable = false;
      const query = communitySearchInput.value.trim() || payload.prompt || promptInput.value.trim();
      setCommunitySearchStatus("正在搜索作品仓库...");
      try {{
        const items = await fetchCommunityWorks(query, 6);
        renderCommunitySearchResults(items, payload);
        return items;
      }} catch (err) {{
        const rawMsg = err && err.message ? err.message : "";
        if (/render backend/i.test(rawMsg)) {{
          backendUnavailable = true;
          setCommunitySearchStatus("作品仓库服务当前未连接（本地模式）。生成动画不受影响；部署渲染后端后即可复用社区作品。", "warn");
          communitySearchBtn.disabled = true;
          communitySearchInput.disabled = true;
          communitySearchInput.placeholder = "仓库服务未连接";
        }} else {{
          setCommunitySearchStatus(rawMsg || "仓库搜索失败，仍可直接生成。", "warn");
        }}
        return [];
      }} finally {{
        if (!backendUnavailable) {{
          communitySearchBtn.disabled = false;
        }}
      }}
    }}

    async function searchCommunityWork(payload) {{
      if (payload.noRender || !payload.prompt) return null;
      communitySearchInput.value = payload.prompt;
      const items = await searchCommunityRepository(payload);
      return items.length ? items[0] : null;
    }}

    async function applyCommunityWork(item, payload) {{
      communityWorkId = item.workId || item.id || "";
      latestCode = item.code || "";
      latestSceneName = item.sceneName || item.scene_name || payload.sceneName || "GeneratedScene";
      latestVideoUrl = item.videoUrl || item.video_url || "";
      latestRenderJobId = item.renderJobId || item.render_job_id || "";
      codeOutput.textContent = latestCode || "# 社区作品没有返回代码";
      sceneTag.textContent = "Scene: " + latestSceneName + " · 社区复用";
      fileTag.textContent = "File: community-work";
      requestTag.textContent = "Req: community-" + (communityWorkId || "-");
      setWarnings([]);
      clearAlignment();
      if (latestVideoUrl) {{
        videoPlayer.src = latestVideoUrl;
        videoCard.classList.add("visible");
        enterLearningMode();
      }}
      setCommunityActions("reused", "已复用社区高分或精选作品，可为它评分。");
      setCommunitySearchStatus("已从作品仓库复用这个动画。", "success");
      finishProcess();
      setStatus("已复用社区高分作品，无需重新生成和渲染。", "success");
      if (communityWorkId) {{
        fetch(`/api/community/works/${{communityWorkId}}/reuse`, {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ query: payload.prompt }})
        }}).catch(() => undefined);
      }}
    }}

    async function publishCommunityWork() {{
      if (!latestPrompt || !latestCode || !latestVideoUrl) {{
        setStatus("当前作品缺少可发布的视频地址。", "warn");
        return;
      }}
      publishWorkBtn.disabled = true;
      try {{
        const response = await fetch("/api/community/works", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            title: latestPrompt.slice(0, 60),
            prompt: latestPrompt,
            sceneName: latestSceneName,
            code: latestCode,
            videoUrl: latestVideoUrl,
            renderJobId: latestRenderJobId
          }})
        }});
        const data = await response.json();
        if (!response.ok || !data.ok) throw new Error(data.error || "提交失败");
        communityWorkId = data.work && data.work.workId ? data.work.workId : "";
        setCommunityActions("submitted", "已提交到候选仓库，审阅通过后进入社区复用库。");
        setCommunitySearchStatus("已提交候选仓库，审阅通过后会出现在公开搜索里。", "success");
        setStatus("已提交到候选仓库，审阅通过后进入社区复用库。", "success");
      }} catch (err) {{
        setStatus(friendlyError(err, "提交失败"), "error");
      }} finally {{
        publishWorkBtn.disabled = false;
      }}
    }}

    async function rateCommunityWork(rating) {{
      if (!communityWorkId) return;
      try {{
        const response = await fetch(`/api/community/works/${{communityWorkId}}/rating`, {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ rating, raterKey: communityRaterKey() }})
        }});
        const data = await response.json();
        if (!response.ok || !data.ok) throw new Error(data.error || "评分失败");
        setStatus("评分已保存，谢谢反馈。", "success");
      }} catch (err) {{
        setStatus(friendlyError(err, "评分失败"), "error");
      }}
    }}

    function reviewDecisionLabel(decision) {{
      return {{
        approve: "通过公开",
        feature: "设为精选",
        quarantine: "退回观察",
        hide: "隐藏",
        reject: "拒绝"
      }}[decision] || decision;
    }}

    function reviewToken() {{
      const token = reviewTokenInput.value.trim();
      if (token) safeStorageSet("aegis.community.reviewToken", token);
      return token;
    }}

    function setReviewStatus(message) {{
      reviewQueueStatus.textContent = message;
    }}

    function renderReviewQueue(items) {{
      reviewQueueList.replaceChildren();
      if (!items.length) {{
        setReviewStatus("当前状态下没有待处理作品。");
        return;
      }}
      setReviewStatus(`待处理作品：${{items.length}} 个`);
      items.forEach((item) => {{
        const card = document.createElement("article");
        card.className = "review-item";
        const title = document.createElement("strong");
        title.textContent = item.title || item.prompt || "未命名作品";
        const prompt = document.createElement("div");
        prompt.textContent = (item.prompt || "").slice(0, 180);
        const meta = document.createElement("div");
        meta.className = "review-meta";
        ["status", "reviewStage", "reviewStatus", "qualityScore", "ratingAvg"].forEach((key) => {{
          const value = item[key];
          if (value === undefined || value === null || value === "") return;
          const tag = document.createElement("span");
          tag.className = "tag";
          tag.textContent = `${{key}}: ${{value}}`;
          meta.appendChild(tag);
        }});
        const actions = document.createElement("div");
        actions.className = "review-actions";
        ["approve", "feature", "quarantine", "hide", "reject"].forEach((decision) => {{
          const button = document.createElement("button");
          button.type = "button";
          button.className = "ghost-btn";
          button.textContent = reviewDecisionLabel(decision);
          button.addEventListener("click", () => reviewCommunityWork(item.workId || item.id, decision));
          actions.appendChild(button);
        }});
        card.appendChild(title);
        card.appendChild(prompt);
        card.appendChild(meta);
        card.appendChild(actions);
        reviewQueueList.appendChild(card);
      }});
    }}

    async function loadReviewQueue() {{
      const token = reviewToken();
      if (!token) {{
        setReviewStatus("请先输入审阅 Token。");
        return;
      }}
      loadReviewQueueBtn.disabled = true;
      setReviewStatus("正在刷新候选队列...");
      try {{
        const status = encodeURIComponent(reviewStatusSelect.value || "candidate");
        const response = await fetch(`/api/community/review/queue?status=${{status}}&limit=20`, {{
          cache: "no-store",
          headers: {{ "X-Review-Token": token }}
        }});
        const data = await response.json();
        if (!response.ok || !data.ok) throw new Error(data.error || "刷新失败");
        renderReviewQueue(Array.isArray(data.items) ? data.items : []);
      }} catch (err) {{
        const rawMsg = err && err.message ? err.message : "";
        if (/render backend/i.test(rawMsg)) {{
          setReviewStatus("审阅服务当前未连接（本地模式）。部署渲染后端后即可使用审阅队列。");
        }} else {{
          setReviewStatus(rawMsg || "刷新失败");
        }}
      }} finally {{
        loadReviewQueueBtn.disabled = false;
      }}
    }}

    async function reviewCommunityWork(workId, decision) {{
      const token = reviewToken();
      if (!token || !workId) return;
      try {{
        const response = await fetch(`/api/community/works/${{workId}}/review`, {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            decision,
            reviewToken: token,
            reviewerLabel: "Aegis 管理员"
          }})
        }});
        const data = await response.json();
        if (!response.ok || !data.ok) throw new Error(data.error || "审阅失败");
        setReviewStatus(`已处理：${{reviewDecisionLabel(decision)}}`);
        await loadReviewQueue();
      }} catch (err) {{
        setReviewStatus(err && err.message ? err.message : "审阅失败");
      }}
    }}

    function enterLearningMode() {{
      document.body.classList.add("learning-mode");
      document.body.classList.remove("show-code");
      toggleCodeBtn.textContent = "查看代码";
    }}

    function exitLearningMode() {{
      document.body.classList.remove("learning-mode", "show-code");
      toggleCodeBtn.textContent = "查看代码";
      form.scrollIntoView({{ behavior: "smooth", block: "start" }});
    }}

    function stageIndexFor(stage) {{
      if (stage === "brief" || stage === "model" || stage === "precheck" || stage === "validation" || stage === "queued") return 0;
      if (stage === "render") return 1;
      if (stage === "repair" || stage === "failed") return 2;
      if (stage === "alignment" || stage === "complete") return 3;
      return 0;
    }}

    function renderJobSnapshot(job) {{
      if (!job) return;
      processPanel.classList.add("visible");
      setProcessStage(stageIndexFor(job.stage));
      if (job.currentStudentMessage) {{
        processMessage.textContent = job.currentStudentMessage;
      }}
      const events = Array.isArray(job.events) ? job.events.slice(-8) : [];
      processFeed.replaceChildren();
      events.forEach((event) => {{
        const item = document.createElement("div");
        item.className = "process-feed-item" + (event.severity === "warn" || event.severity === "error" ? " warn" : "");
        const attempt = event.attempt ? `第 ${{event.attempt}} 次 · ` : "";
        item.textContent = attempt + (event.studentMessage || event.stage || "处理中");
        processFeed.appendChild(item);
      }});
      const technical = Array.isArray(job.technicalEvents) ? job.technicalEvents.slice(-12) : [];
      techLog.textContent = technical.map((event) => {{
        const attempt = event.attempt ? ` attempt=${{event.attempt}}` : "";
        return `[${{event.time || ""}}] ${{event.stage || "event"}}${{attempt}} ${{event.technicalMessage || ""}}`;
      }}).join("\\n");
    }}

    async function startAutoRender(code, sceneName, retryCount = 0) {{
      if (!code) return;
      setStatus("代码已生成，正在提交渲染任务...", "");
      let renderResponse = null;
      let renderData = null;

      try {{
        renderResponse = await fetch("/api/render", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", ...await window.aegisHeaders() }},
          body: JSON.stringify({{ code, sceneName, renderMode: "auto" }})
        }});
        renderData = await renderResponse.json();
      }} catch (e) {{
        stopProcess();
        setStatus("渲染后端连接失败，已生成代码但无法渲染视频。", "warn");
        return;
      }}

      if (!renderResponse.ok || !renderData || renderData.error) {{
        stopProcess();
        const err = (renderData && renderData.error) || "渲染任务提交失败";
        setStatus("渲染提交失败: " + err, "error");
        return;
      }}

      const jobId = renderData.job_id;
      latestRenderJobId = jobId;
      const statusUrl = renderData.status_url || `/status/${{jobId}}`;
      const downloadUrl = renderData.download_url || `/download/${{jobId}}`;
      setStatus(`渲染任务已创建 (ID: ${{jobId.slice(0,8)}})，正在渲染视频...`, "");

      // Poll render status
      for (let i = 0; i < 300; i++) {{
        await new Promise(r => setTimeout(r, 2000));
        let statusResp;
        try {{
          statusResp = await fetch(`/api/render/status/${{jobId}}`);
        }} catch (e) {{
          continue;
        }}
        if (!statusResp.ok) continue;
        const statusData = await statusResp.json();
        if (statusData.status === "done" || statusData.status === "completed") {{
          // Try to get video URL
          let videoUrl = null;
          if (statusData.video_url) {{
            videoUrl = statusData.video_url;
          }} else if (statusData.download_url) {{
            videoUrl = `/api/render/download/${{jobId}}`;
          }} else {{
            // Fallback: try gateway download endpoint directly
            try {{
              const dlResp = await fetch(`/api/render/download/${{jobId}}`);
              if (dlResp.ok) {{
                const dlType = dlResp.headers.get("content-type") || "";
                if (dlType.includes("application/json")) {{
                  const dlData = await dlResp.json();
                  videoUrl = dlData.video_url || `/api/render/download/${{jobId}}`;
                }} else {{
                  videoUrl = `/api/render/download/${{jobId}}`;
                }}
              }}
            }} catch (e) {{}}
          }}
          if (videoUrl) {{
            latestVideoUrl = videoUrl;
            // G1: 渲染完成后把视频地址合并进 lastWork。
            saveLastWork({{ videoUrl: videoUrl, videoId: "" }});
            videoPlayer.src = videoUrl;
            videoCard.classList.add("visible");
            enterLearningMode();
            setCommunityActions("rendered", "视频已生成，可提交入库审阅。");
            finishProcess();
            setStatus("视频渲染完成！", "success");
          }} else {{
            stopProcess();
            setStatus("渲染完成，但无法获取视频地址。", "warn");
          }}
          return;
        }}
        if (statusData.status === "failed" || statusData.status === "error") {{
          const errMsg = statusData.error || statusData.error_message || "渲染失败";
          const retryableRestart = /restart|resubmit|重启|重新提交/i.test(errMsg);
          if (retryableRestart && retryCount < 1) {{
            setStatus("渲染实例刚重启，正在自动重提一次...", "warn");
            return startAutoRender(code, sceneName, retryCount + 1);
          }}
          stopProcess();
          setStatus("渲染失败: " + errMsg + "（渲染任务ID: " + jobId + "）", "error");
          if (statusData.stderr) {{
            console.error("Render stderr:", statusData.stderr);
          }}
          return;
        }}
      }}
      stopProcess();
      setStatus("渲染超时，请稍后手动刷新检查。", "warn");
    }}

    function applyGenerateResult(data, payload, requestId) {{
      codeOutput.textContent = data.code || "# 未返回代码";
      latestCode = data.code || "";
      latestSceneName = data.sceneName || payload.sceneName || "GeneratedScene";
      sceneTag.textContent = "Scene: " + (data.sceneName || "-");
      fileTag.textContent = "File: " + (data.codeFile || "-");
      if (data.providerName) {{
        sceneTag.textContent += " · " + data.providerName;
      }}
      setWarnings(data.warnings || []);

      if (data.videoId) {{
        videoPlayer.src = "/api/video/" + data.videoId;
        videoCard.classList.add("visible");
        const videoEmpty = document.getElementById("videoEmpty");
        if (videoEmpty) {{
          videoEmpty.style.display = "none";
        }}
        enterLearningMode();
        finishProcess();
        const dlBtn = document.getElementById("downloadVideoBtn");
        if (dlBtn) {{
          dlBtn.style.display = "inline-flex";
          dlBtn.onclick = function () {{
            const a = document.createElement("a");
            a.href = videoPlayer.src;
            a.download = (latestSceneName || "aegis-animation") + ".mp4";
            document.body.appendChild(a);
            a.click();
            a.remove();
          }};
        }}
        if (data.alignment) {{
          setAlignment(data.alignment);
        }} else {{
          clearAlignment();
        }}
      }} else {{
        clearAlignment();
      }}

      const warningText = Array.isArray(data.warnings) && data.warnings.length
        ? " | 已自动做兼容修复"
        : "";
      const reqText = requestId && requestId !== "-" ? " | 诊断ID: " + requestId : "";
      setStatus((data.message || "处理完成") + warningText + reqText, "success");

      // G1: 生成成功后持久化 lastWork，供刷新后「继续上次」恢复。
      if (latestCode) {{
        saveLastWork({{
          prompt: latestPrompt,
          sceneName: latestSceneName,
          requestId: requestId || "",
          code: latestCode,
          videoId: data.videoId || "",
          videoUrl: data.videoId ? "/api/video/" + data.videoId : ""
        }});
      }}
      safeStorageSet("aegis.lastJob", "");
      refreshResumeEntry();

      // Auto-trigger render if code was generated and noRender is not checked
      if (latestCode && !payload.noRender && !data.videoId) {{
        startAutoRender(latestCode, latestSceneName);
      }}
    }}

    // 仅当待清任务确为当前记录的 lastJob 时才清除，避免恢复轮询中的旧任务失败误清新任务的记录。
    function clearLastJobIfCurrent(jobId) {{
      const stored = safeStorageGet("aegis.lastJob");
      if (!stored) return;
      try {{
        const parsed = JSON.parse(stored);
        if (!parsed || !parsed.jobId || parsed.jobId === jobId) safeStorageSet("aegis.lastJob", "");
      }} catch (e) {{
        safeStorageSet("aegis.lastJob", "");
      }}
    }}

    async function waitForJob(statusUrl, payload) {{
      // G8: 12 分钟总超时——超时抛错由调用方 catch 统一 stopProcess + 显示错误。
      const waitStartedAt = Date.now();
      const WAIT_JOB_TIMEOUT_MS = 12 * 60 * 1000;
      const waitedJobId = (statusUrl.split("/api/jobs/")[1] || "").split(/[/?]/)[0];
      while (true) {{
        if (Date.now() - waitStartedAt > WAIT_JOB_TIMEOUT_MS) {{
          clearLastJobIfCurrent(waitedJobId);
          throw new Error("任务等待超时（超过 12 分钟仍未完成），已停止轮询。请检查服务日志或稍后重试。");
        }}
        const response = await fetch(statusUrl, {{ cache: "no-store" }});
        const job = await response.json();
        if (!response.ok || !job.ok) {{
          throw new Error(job.error || "无法读取任务状态");
        }}
        renderJobSnapshot(job);
        requestTag.textContent = "Req: " + (job.requestId || job.jobId || "-");
        if (job.status === "succeeded") {{
          applyGenerateResult(job.result || {{}}, payload, job.requestId || job.jobId || "-");
          return;
        }}
        if (job.status === "failed") {{
          clearLastJobIfCurrent(job.jobId || waitedJobId);
          const err = job.error || {{}};
          codeOutput.textContent = err.code || codeOutput.textContent || "# 这次没有可用代码";
          if (err.code) latestCode = err.code;
          if (err.sceneName) latestSceneName = err.sceneName;
          setWarnings(err.warnings || []);
          const detail = err.studentMessage || job.currentStudentMessage || err.detail || err.error || "任务失败";
          throw new Error(detail + " | 诊断ID: " + (job.requestId || job.jobId || "-"));
        }}
        await new Promise((resolve) => setTimeout(resolve, 1200));
      }}
    }}

    function setWarnings(warnings) {{
      if (Array.isArray(warnings) && warnings.length) {{
        warningBox.textContent = "自动兼容修复: " + warnings.join(" ; ");
        warningBox.classList.add("visible");
      }} else {{
        warningBox.textContent = "";
        warningBox.classList.remove("visible");
      }}
    }}

    function formatTime(value) {{
      const seconds = Number(value || 0);
      const minutes = Math.floor(seconds / 60);
      const rest = Math.max(0, seconds - minutes * 60);
      return `${{minutes}}:${{rest.toFixed(1).padStart(4, "0")}}`;
    }}

    function clearAlignment() {{
      currentAlignment = null;
      alignmentPanel.classList.remove("visible");
      alignmentSummary.textContent = "等待渲染完成后生成段落对齐。";
      alignmentWarning.textContent = "";
      alignmentWarning.classList.remove("visible");
      alignmentList.replaceChildren();
      realignBtn.disabled = !latestCode;
    }}

    function findActiveSegment(currentTime) {{
      if (!currentAlignment || !Array.isArray(currentAlignment.segments)) return null;
      return currentAlignment.segments.find((segment) => {{
        return Number(segment.startTime) <= currentTime && currentTime < Number(segment.endTime);
      }}) || currentAlignment.segments[currentAlignment.segments.length - 1] || null;
    }}

    function updateActiveSegment() {{
      const active = findActiveSegment(videoPlayer.currentTime || 0);
      Array.from(alignmentList.children).forEach((node) => {{
        node.classList.toggle("active", Boolean(active) && node.dataset.segmentId === active.id);
      }});
    }}

    function seekToSegment(segment) {{
      if (!segment) return;
      videoPlayer.currentTime = Math.max(0, Number(segment.startTime) || 0);
      updateActiveSegment();
    }}

    function renderAlignment() {{
      alignmentList.replaceChildren();
      const segments = Array.isArray(currentAlignment && currentAlignment.segments)
        ? currentAlignment.segments
        : [];
      segments.forEach((segment) => {{
        const card = document.createElement("button");
        card.type = "button";
        card.className = "segment-card";
        card.dataset.segmentId = segment.id;
        if (segment.confidence === "low") {{
          card.classList.add("low-confidence");
        }}

        const top = document.createElement("div");
        top.className = "segment-top";
        const title = document.createElement("span");
        title.className = "segment-title";
        title.textContent = segment.title || "教学段落";
        const time = document.createElement("span");
        time.className = "segment-time";
        time.textContent = `${{formatTime(segment.startTime)}} - ${{formatTime(segment.endTime)}}`;
        top.append(title, time);

        const script = document.createElement("p");
        script.className = "segment-script";
        renderRichText(script, segment.script, "这一段解释当前画面背后的概念含义。");

        const intent = document.createElement("div");
        intent.className = "segment-intent";
        if (segment.visualIntent) {{
          intent.appendChild(document.createTextNode("视觉对应："));
          const intentText = document.createElement("span");
          renderRichText(intentText, segment.visualIntent);
          intent.appendChild(intentText);
        }}

        card.append(top, script, intent);
        card.addEventListener("click", () => seekToSegment(segment));
        alignmentList.appendChild(card);
      }});
      updateActiveSegment();
    }}

    function setAlignment(alignment) {{
      currentAlignment = alignment || null;
      if (!currentAlignment) {{
        clearAlignment();
        return;
      }}

      const segments = Array.isArray(currentAlignment.segments) ? currentAlignment.segments : [];
      const confidence = currentAlignment.confidence || "medium";
      alignmentPanel.classList.add("visible");
      alignmentSummary.textContent = `段落数：${{segments.length}} · 置信度：${{confidence}} · 点击段落可跳转视频`;
      const warnings = Array.isArray(currentAlignment.warnings) ? currentAlignment.warnings.filter(Boolean) : [];
      if (warnings.length) {{
        alignmentWarning.textContent = warnings.join(" ; ");
        alignmentWarning.classList.add("visible");
      }} else {{
        alignmentWarning.textContent = "";
        alignmentWarning.classList.remove("visible");
      }}
      realignBtn.disabled = !latestCode;
      renderAlignment();
    }}

    toggleKey.addEventListener("click", () => {{
      apiKeyInput.type = apiKeyInput.type === "password" ? "text" : "password";
      toggleKey.textContent = apiKeyInput.type === "password" ? "显示" : "隐藏";
    }});

    copyCodeBtn.addEventListener("click", async () => {{
      try {{
        await navigator.clipboard.writeText(codeOutput.textContent || "");
        copyCodeBtn.textContent = "已复制";
        setTimeout(() => (copyCodeBtn.textContent = "复制代码"), 1200);
      }} catch (_e) {{
        copyCodeBtn.textContent = "复制失败";
        setTimeout(() => (copyCodeBtn.textContent = "复制代码"), 1200);
      }}
    }});

    editAgainBtn.addEventListener("click", exitLearningMode);

    toggleCodeBtn.addEventListener("click", () => {{
      const showing = document.body.classList.toggle("show-code");
      toggleCodeBtn.textContent = showing ? "隐藏代码" : "查看代码";
    }});

    visionImageInput.addEventListener("change", () => {{
      const file = visionImageInput.files && visionImageInput.files[0];
      if (file) analyzeVisionFile(file);
    }});

    visionUseBtn.addEventListener("click", () => {{
      if (!visionSuggestedPrompt) {{
        setStatus("还没有可用的图片理解结果。", "error");
        return;
      }}
      promptInput.value = visionSuggestedPrompt;
      updatePromptPreview();
      setStatus("已把图片理解结果写入问题框，可以继续编辑或直接生成。", "");
    }});

    visionReuploadBtn.addEventListener("click", () => {{
      visionImageInput.value = "";
      visionSuggestedPrompt = "";
      visionConfirmCard.classList.remove("visible");
      visionImageInput.click();
    }});

    visionDropZone.addEventListener("dragover", (event) => {{
      event.preventDefault();
      visionDropZone.classList.add("drag-over");
    }});
    visionDropZone.addEventListener("dragleave", () => visionDropZone.classList.remove("drag-over"));
    visionDropZone.addEventListener("drop", (event) => {{
      event.preventDefault();
      visionDropZone.classList.remove("drag-over");
      const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
      if (file) analyzeVisionFile(file);
    }});
    document.addEventListener("paste", (event) => {{
      const visionField = visionImageInput.closest(".field");
      if (!visionField || visionField.hidden) return;
      const items = Array.from((event.clipboardData && event.clipboardData.items) || []);
      const imageItem = items.find((item) => item.type && item.type.startsWith("image/"));
      if (!imageItem) return;
      const file = imageItem.getAsFile();
      if (file) analyzeVisionFile(file);
    }});

    communitySearchBtn.addEventListener("click", () => {{
      searchCommunityRepository();
    }});
    communitySearchInput.addEventListener("keydown", (event) => {{
      if (event.key !== "Enter") return;
      event.preventDefault();
      searchCommunityRepository();
    }});

    form.addEventListener("submit", async (event) => {{
      event.preventDefault();
      const preset = activePreset();
      if (!promptInput.value.trim()) {{
        setStatus("请先输入要讲的概念。", "error");
        promptInput.focus();
        return;
      }}
      if (!preset.serverManaged && preset.requiresApiKey && !apiKeyInput.value.trim()) {{
        setStatus(`使用 ${{preset.name || providerSelect.value}} 需要填写 API Key：请展开高级设置补上后再生成。`, "error");
        const advancedPanel = document.querySelector("details.advanced");
        if (advancedPanel) advancedPanel.open = true;
        apiKeyInput.focus();
        return;
      }}
      submitBtn.disabled = true;
      document.body.classList.remove("learning-mode", "show-code");
      toggleCodeBtn.textContent = "查看代码";
      setStatus("请求已发送，正在生成代码...", "");
      startProcess();
      resetProcessDetails();
      setWarnings([]);
      latestPrompt = "";
      latestCode = "";
      latestSceneName = "GeneratedScene";
      latestProviderPayload = null;
      latestVideoUrl = "";
      latestRenderJobId = "";
      communityWorkId = "";
      requestTag.textContent = "Req: -";
      videoCard.classList.remove("visible");
      videoPlayer.removeAttribute("src");
      videoPlayer.load();
      const dlBtn = document.getElementById("downloadVideoBtn");
      if (dlBtn) {{
        dlBtn.style.display = "none";
        dlBtn.onclick = null;
      }}
      clearAlignment();
      setCommunityActions();
      communitySearchList.replaceChildren();
      setCommunitySearchStatus("正在准备仓库检索...");

      const payload = {{
        provider: providerSelect.value,
        apiKey: preset.serverManaged ? "" : apiKeyInput.value.trim(),
        prompt: promptInput.value.trim(),
        model: modelInput.value.trim() || activePreset().defaultModel || "{DEFAULT_MODEL}",
        baseUrl: preset.serverManaged ? "" : baseUrlInput.value.trim(),
        endpoint: preset.serverManaged ? "" : baseUrlInput.value.trim(),
        sceneName: document.getElementById("sceneName").value.trim() || "GeneratedScene",
        temperature: Number(document.getElementById("temperature").value || 0.2),
        quality: (document.getElementById("renderQuality") || {{}}).value || "m",
        noRender: document.getElementById("noRender").checked
      }};
      latestPrompt = payload.prompt;
      latestSceneName = payload.sceneName;
      latestProviderPayload = {{ ...payload }};
      if (!preset.serverManaged) {{
        safeStorageSet(`aegis.model.${{payload.provider}}`, payload.model);
        safeStorageSet(`aegis.baseUrl.${{payload.provider}}`, payload.baseUrl);
      }}

      try {{
        const communityWork = await searchCommunityWork(payload);
        if (communityWork) {{
          await applyCommunityWork(communityWork, payload);
          return;
        }}
        const response = await fetch("/api/generate/start", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", ...await window.aegisHeaders() }},
          body: JSON.stringify(payload)
        }});
        const data = await response.json();
        if (!response.ok || !data.ok) {{
          const detail = data.detail ? " | " + data.detail : "";
          const reqText = data.requestId ? " | 诊断ID: " + data.requestId : "";
          throw new Error((data.error || "请求失败") + detail + reqText);
        }}
        requestTag.textContent = "Req: " + (data.requestId || data.jobId || "-");
        // G1: 提交时持久化 lastJob，刷新后可恢复进行中的任务（同步云端流无 statusUrl，不持久化）。
        if (data.statusUrl) {{
          safeStorageSet("aegis.lastJob", JSON.stringify({{
            jobId: data.jobId || data.requestId || "",
            prompt: payload.prompt,
            startedAt: Date.now()
          }}));
        }}
        await waitForJob(data.statusUrl, payload);
      }} catch (err) {{
        stopProcess();
        setStatus(err && err.message ? err.message : "请求异常", "error");
      }} finally {{
        submitBtn.disabled = false;
      }}
    }});

    videoPlayer.addEventListener("timeupdate", updateActiveSegment);
    videoPlayer.addEventListener("loadedmetadata", updateActiveSegment);
    promptInput.addEventListener("input", updatePromptPreview);
    publishWorkBtn.addEventListener("click", publishCommunityWork);
    reviewTokenInput.value = safeStorageGet("aegis.community.reviewToken") || "";
    loadReviewQueueBtn.addEventListener("click", loadReviewQueue);
    reviewStatusSelect.addEventListener("change", () => {{
      if (reviewTokenInput.value.trim()) loadReviewQueue();
    }});
    ratingButtons.forEach((button) => {{
      button.addEventListener("click", () => rateCommunityWork(Number(button.dataset.rating || 0)));
    }});

    realignBtn.addEventListener("click", async () => {{
      if (!latestPrompt || !latestCode || !latestProviderPayload) return;
      realignBtn.disabled = true;
      const previousText = realignBtn.textContent;
      realignBtn.textContent = "对齐中...";
      try {{
        const payload = {{
          ...latestProviderPayload,
          prompt: latestPrompt,
          code: latestCode,
          sceneName: latestSceneName,
          videoDuration: Number.isFinite(videoPlayer.duration) ? videoPlayer.duration : null
        }};
        const response = await fetch("/api/align", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", ...await window.aegisHeaders() }},
          body: JSON.stringify(payload)
        }});
        const data = await response.json();
        if (!response.ok || !data.ok) {{
          throw new Error(data.error || "重新对齐失败");
        }}
        setAlignment(data.alignment);
        setStatus("讲稿已重新对齐。", "success");
      }} catch (err) {{
        setStatus(err && err.message ? err.message : "重新对齐失败", "error");
      }} finally {{
        realignBtn.textContent = previousText;
        realignBtn.disabled = !latestCode;
      }}
    }});

    renderProviderOptions();
    updateProviderUI(false);
    updatePromptPreview();

    // ── G1: 继续上次（lastWork / lastJob 持久化恢复）──
    const resumeEntry = document.getElementById("resumeEntry");
    const resumeWorkBtn = document.getElementById("resumeWorkBtn");
    const resumeWorkLabel = document.getElementById("resumeWorkLabel");
    const RESUME_JOB_MAX_AGE_MS = 15 * 60 * 1000;

    function readStoredJson(key) {{
      const raw = safeStorageGet(key);
      if (!raw) return null;
      try {{
        const parsed = JSON.parse(raw);
        return parsed && typeof parsed === "object" ? parsed : null;
      }} catch (e) {{ return null; }}
    }}

    function saveLastWork(patch) {{
      const current = readStoredJson("aegis.lastWork") || {{}};
      const next = Object.assign(current, patch, {{ savedAt: Date.now() }});
      safeStorageSet("aegis.lastWork", JSON.stringify(next));
    }}

    function refreshResumeEntry() {{
      const lastWork = readStoredJson("aegis.lastWork");
      const lastJob = readStoredJson("aegis.lastJob");
      if (!lastWork && !(lastJob && lastJob.jobId)) {{
        resumeEntry.hidden = true;
        return;
      }}
      const label = (lastWork && (lastWork.prompt || lastWork.sceneName)) || (lastJob && lastJob.prompt) || "";
      resumeWorkLabel.textContent = String(label || "上次的作品").slice(0, 24);
      resumeEntry.hidden = false;
    }}

    function buildResumePayload(lastWork) {{
      const preset = activePreset();
      return {{
        provider: providerSelect.value,
        apiKey: preset.serverManaged ? "" : apiKeyInput.value.trim(),
        prompt: (lastWork && lastWork.prompt) || "",
        model: modelInput.value.trim() || preset.defaultModel || "{DEFAULT_MODEL}",
        baseUrl: preset.serverManaged ? "" : baseUrlInput.value.trim(),
        endpoint: preset.serverManaged ? "" : baseUrlInput.value.trim(),
        sceneName: (lastWork && lastWork.sceneName) || "GeneratedScene",
        temperature: 0.2,
        quality: "m",
        noRender: false
      }};
    }}

    function restoreLastWork(lastWork) {{
      if (!lastWork) return;
      if (lastWork.prompt) {{
        promptInput.value = String(lastWork.prompt);
        promptInput.dispatchEvent(new Event("input", {{ bubbles: true }}));
        latestPrompt = String(lastWork.prompt);
      }}
      if (lastWork.code) {{
        latestCode = String(lastWork.code);
        codeOutput.textContent = latestCode;
      }}
      if (lastWork.sceneName) {{
        latestSceneName = String(lastWork.sceneName);
      }}
      sceneTag.textContent = "Scene: " + latestSceneName;
      if (lastWork.requestId) {{
        requestTag.textContent = "Req: " + lastWork.requestId;
      }}
      if (lastWork.videoUrl || lastWork.videoId) {{
        const url = lastWork.videoUrl || "/api/video/" + lastWork.videoId;
        latestVideoUrl = url;
        videoPlayer.addEventListener("error", () => {{
          setStatus("上次视频缓存已失效，已恢复代码；可重新生成视频。", "warn");
        }}, {{ once: true }});
        videoPlayer.src = url;
        videoCard.classList.add("visible");
        const videoEmpty = document.getElementById("videoEmpty");
        if (videoEmpty) {{
          videoEmpty.style.display = "none";
        }}
      }}
      // 让「重新对齐讲稿」在恢复后也可用。
      const preset = activePreset();
      latestProviderPayload = {{
        provider: providerSelect.value,
        apiKey: preset.serverManaged ? "" : apiKeyInput.value.trim(),
        prompt: latestPrompt,
        model: modelInput.value.trim() || preset.defaultModel || "{DEFAULT_MODEL}",
        baseUrl: preset.serverManaged ? "" : baseUrlInput.value.trim(),
        endpoint: preset.serverManaged ? "" : baseUrlInput.value.trim(),
        sceneName: latestSceneName,
        temperature: 0.2,
        quality: "m",
        noRender: false
      }};
      realignBtn.disabled = !latestCode;
    }}

    function jobStatusUrl(jobId) {{
      return "/api/jobs/" + encodeURIComponent(String(jobId));
    }}

    async function probeLastJob(jobId) {{
      try {{
        const response = await fetch(jobStatusUrl(jobId), {{ cache: "no-store" }});
        const job = await response.json();
        if (!response.ok || !job.ok) return null;
        return job;
      }} catch (e) {{
        return null;
      }}
    }}

    function enterBenchView() {{
      document.body.classList.remove("landing");
      window.scrollTo(0, 0);
    }}

    async function resumeWaitingJob(lastJob) {{
      const payload = buildResumePayload(readStoredJson("aegis.lastWork"));
      startProcess();
      processStartedAt = Number(lastJob.startedAt) || processStartedAt;
      setStatus("检测到上次任务仍在进行中，正在恢复进度...", "");
      try {{
        await waitForJob(jobStatusUrl(lastJob.jobId), payload);
      }} catch (err) {{
        stopProcess();
        setStatus(err && err.message ? err.message : "恢复任务状态失败", "error");
      }}
    }}

    resumeWorkBtn.addEventListener("click", async () => {{
      const lastWork = readStoredJson("aegis.lastWork");
      const lastJob = readStoredJson("aegis.lastJob");
      enterBenchView();
      restoreLastWork(lastWork);
      if (lastJob && lastJob.jobId) {{
        const age = Date.now() - Number(lastJob.startedAt || 0);
        const job = await probeLastJob(lastJob.jobId);
        if (job && (job.status === "queued" || job.status === "running")) {{
          if (age >= 0 && age < RESUME_JOB_MAX_AGE_MS) {{
            await resumeWaitingJob(lastJob);
          }} else {{
            setStatus("上次任务已超过 15 分钟，无法恢复进度；已恢复上次的作品，可重新生成。", "warn");
          }}
          return;
        }}
        if (job && job.status === "succeeded") {{
          applyGenerateResult(job.result || {{}}, buildResumePayload(lastWork), job.requestId || job.jobId || "-");
          return;
        }}
      }}
      if (lastWork && (lastWork.videoUrl || lastWork.videoId || lastWork.code)) {{
        setStatus("已恢复上次的作品。", "success");
      }} else {{
        setStatus("上次的任务已结束或已失效，可以重新生成。", "warn");
      }}
    }});

    (function autoResumeInProgressJob() {{
      const lastJob = readStoredJson("aegis.lastJob");
      if (!lastJob || !lastJob.jobId) return;
      const age = Date.now() - Number(lastJob.startedAt || 0);
      if (!Number.isFinite(age) || age < 0 || age >= RESUME_JOB_MAX_AGE_MS) return;
      probeLastJob(lastJob.jobId).then((job) => {{
        if (!job || (job.status !== "queued" && job.status !== "running")) return;
        enterBenchView();
        restoreLastWork(readStoredJson("aegis.lastWork"));
        resumeWaitingJob(lastJob);
      }});
    }})();

    refreshResumeEntry();
  </script>
  <script>

    // ── D 夜航 2.0：主题 / 落地舞台 / 右栏 Tabs ──
    (function () {{
      var root = document.documentElement;
      var saved = null;
      try {{ saved = localStorage.getItem("aegis-theme"); }} catch (e) {{}}
      if (saved === "light") {{ root.setAttribute("data-theme", "light"); }}
      var themeBtn = document.getElementById("themeBtn");
      function themeLabel() {{
        themeBtn.textContent = root.getAttribute("data-theme") === "light" ? "☾ 暗色模式" : "☀︎ 亮色模式";
      }}
      themeLabel();
      themeBtn.addEventListener("click", function () {{
        var toLight = root.getAttribute("data-theme") !== "light";
        if (toLight) {{ root.setAttribute("data-theme", "light"); }} else {{ root.removeAttribute("data-theme"); }}
        try {{ localStorage.setItem("aegis-theme", toLight ? "light" : "dark"); }} catch (e) {{}}
        themeLabel();
      }});

      function enterBench() {{
        document.body.classList.remove("landing");
        window.scrollTo(0, 0);
      }}
      var stagePrompt = document.getElementById("stagePrompt");
      function startFromStage() {{
        var text = stagePrompt.value.trim();
        var warn = document.getElementById("stageWarn");
        if (!text) {{
          if (warn) warn.hidden = false;
          stagePrompt.focus();
          return;
        }}
        if (warn) warn.hidden = true;
        var promptBox = document.getElementById("prompt");
        promptBox.value = text;
        promptBox.dispatchEvent(new Event("input", {{ bubbles: true }}));
        enterBench();
        submitBtn.click();
      }}
      document.getElementById("stageGo").addEventListener("click", startFromStage);
      stagePrompt.addEventListener("keydown", function (e) {{
        if (e.key === "Enter" && !e.shiftKey) {{ e.preventDefault(); startFromStage(); }}
      }});
      Array.prototype.forEach.call(document.querySelectorAll(".ex"), function (el) {{
        el.addEventListener("click", function () {{
          stagePrompt.value = el.getAttribute("data-p");
          startFromStage();
        }});
      }});
      Array.prototype.forEach.call(document.querySelectorAll(".thumb"), function (el) {{
        el.addEventListener("click", function () {{
          var topic = el.getAttribute("data-q") || "";
          var stageBox = document.getElementById("stagePrompt");
          stageBox.value = "用供求图动态演示：" + topic + "。给出关键结论。";
          startFromStage();
        }});
      }});
      Array.prototype.forEach.call(document.querySelectorAll(".rtab"), function (tab) {{
        tab.addEventListener("click", function () {{
          Array.prototype.forEach.call(document.querySelectorAll(".rtab"), function (t) {{
            t.setAttribute("aria-selected", "false");
          }});
          Array.prototype.forEach.call(document.querySelectorAll(".rpane"), function (p) {{
            p.classList.remove("active");
          }});
          tab.setAttribute("aria-selected", "true");
          var pane = document.getElementById(tab.getAttribute("data-pane"));
          if (pane) {{ pane.classList.add("active"); }}
        }});
      }});
    }})();
  </script>
</body>
</html>
"""
    if AEGIS_CLOUD_GENERATE_URL:
        html = html.replace('fetch("/api/generate/start"', 'fetch("/api/generate"')
        html = html.replace(
            "await waitForJob(data.statusUrl, payload);",
            'applyGenerateResult(data, payload, data.requestId || "-");',
        )
    return html.replace("</head>", access_script(local, public) + "</head>", 1)


def proxy_cloud_generate(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not AEGIS_CLOUD_GENERATE_URL:
        return HTTPStatus.SERVICE_UNAVAILABLE, {
            "ok": False,
            "error": "Cloud generate proxy is not configured.",
        }
    allowed_payload = {
        "prompt": str(payload.get("prompt", "")),
        "provider": str(payload.get("provider", DEFAULT_PROVIDER)),
        "sceneName": safe_scene_name(str(payload.get("sceneName", "GeneratedScene"))),
        "temperature": payload.get("temperature", 0.2),
        "noRender": bool(payload.get("noRender", False)),
    }
    body = json.dumps(allowed_payload, ensure_ascii=False).encode("utf-8")
    req = urllib_request.Request(
        AEGIS_CLOUD_GENERATE_URL,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib_request.urlopen(req, timeout=180) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return resp.status, parsed if isinstance(parsed, dict) else {"ok": False, "error": "Invalid cloud response."}
    except Exception as exc:
        append_runtime_log("CLOUD_GENERATE_FAIL", f"error={type(exc).__name__}")
        return HTTPStatus.BAD_GATEWAY, {
            "ok": False,
            "error": "云端生成接口暂不可用，请稍后重试。",
        }


def render_backend_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if RENDER_BACKEND_API_KEY:
        headers["X-API-Key"] = RENDER_BACKEND_API_KEY
    return headers


def build_render_backend_submit_payload(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    code = str(payload.get("code", "")).strip()
    if not code:
        return None, {"ok": False, "error": "缺少 code 字段"}

    raw_scene_name = payload.get("sceneName", payload.get("scene_name", "GeneratedScene"))
    scene_name = safe_scene_name(str(raw_scene_name))
    render_mode = str(payload.get("renderMode", payload.get("render_mode", "auto"))).strip() or "auto"

    code, _notes = apply_runtime_compatibility_fixes(code)
    scene_name = detect_scene_name(code, scene_name)
    return {"code": code, "scene_name": scene_name, "render_mode": render_mode}, None


def proxy_render_backend(
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: int = 15,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    if not RENDER_BACKEND_URL:
        return HTTPStatus.SERVICE_UNAVAILABLE, {
            "ok": False,
            "error": "Local render backend is not configured.",
        }

    def build_headers() -> dict[str, str]:
        headers = render_backend_headers()
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def try_once() -> tuple[int, str] | None:
        url = f"{RENDER_BACKEND_URL}{path}"
        try:
            if method == "POST" and payload is not None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib_request.Request(
                    url,
                    data=body,
                    headers=build_headers(),
                    method="POST",
                )
            else:
                req = urllib_request.Request(
                    url,
                    headers=build_headers(),
                    method=method,
                )
            with urllib_request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib_error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")
        except (urllib_error.URLError, socket.error, TimeoutError, OSError):
            return None

    result = try_once()
    if result is None:
        try:
            req = urllib_request.Request(
                f"{RENDER_BACKEND_URL}/health",
                headers=render_backend_headers(),
                method="GET",
            )
            urllib_request.urlopen(req, timeout=5)
        except Exception:
            pass
        time.sleep(1)
        result = try_once()

    if result is None:
        return HTTPStatus.BAD_GATEWAY, {
            "ok": False,
            "error": "Local render backend connection failed.",
        }

    status, body = result
    try:
        parsed = json.loads(body) if body else {}
    except json.JSONDecodeError:
        parsed = {
            "ok": False,
            "error": "Render backend returned non-JSON response.",
            "raw": body[:200],
        }
    return status, parsed


def proxy_render_backend_raw(path: str, timeout: int = 15) -> tuple[int, bytes, dict[str, str]]:
    if not RENDER_BACKEND_URL:
        return HTTPStatus.SERVICE_UNAVAILABLE, b"", {}

    url = f"{RENDER_BACKEND_URL}{path}"
    try:
        req = urllib_request.Request(url, headers=render_backend_headers(), method="GET")
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib_error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)
    except (urllib_error.URLError, socket.error, TimeoutError, OSError):
        return HTTPStatus.BAD_GATEWAY, b"Local render backend connection failed.", {
            "Content-Type": "text/plain; charset=utf-8",
        }


TOKEN_QUERY_PARAM_RE = re.compile(
    r"(reviewToken|review_token|token|api_key|apikey|key)=([^&\s]*)",
    re.IGNORECASE,
)


def redact_token_params(text: str) -> str:
    """Mask token-like query parameter values before a string hits logs."""
    return TOKEN_QUERY_PARAM_RE.sub(lambda m: f"{m.group(1)}=***", text)


def strip_token_params_from_query(query: str) -> str:
    """Remove token-like query params so secrets never travel in URLs."""
    if not query:
        return ""
    kept = []
    for pair in query.split("&"):
        if not pair:
            continue
        key = pair.split("=", 1)[0].strip().lower()
        if key in {"reviewtoken", "review_token", "token", "api_key", "apikey", "key"}:
            continue
        kept.append(pair)
    return "&".join(kept)


def proxy_community_request(
    route: str,
    *,
    query: str = "",
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    review_token: str = "",
) -> tuple[int, dict[str, Any]]:
    if route == "/api/community/search" and method == "GET":
        backend_path = "/community/search" + (f"?{query}" if query else "")
        return proxy_render_backend(backend_path, method="GET", timeout=15)
    if route == "/api/community/review/queue" and method == "GET":
        backend_path = "/community/review/queue" + (f"?{query}" if query else "")
        extra = {"X-Review-Token": review_token} if review_token else None
        return proxy_render_backend(
            backend_path,
            method="GET",
            timeout=20,
            extra_headers=extra,
        )
    if method != "POST":
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found."}
    if route == "/api/community/works":
        return proxy_render_backend("/community/works", method="POST", payload=payload or {}, timeout=15)
    prefix = "/api/community/works/"
    if route.startswith(prefix):
        suffix = route[len(prefix):]
        parts = [part for part in suffix.split("/") if part]
        if len(parts) == 2 and parts[1] in {"rating", "reuse", "review"}:
            return proxy_render_backend(
                f"/community/works/{parts[0]}/{parts[1]}",
                method="POST",
                payload=payload or {},
                timeout=20,
            )
    return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found."}


class AegisWebHandler(BaseHTTPRequestHandler):
    server_version = "AegisWeb/0.1"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError) as exc:
            append_runtime_log("CLIENT_DISCONNECT", f"json_response status={status} error={exc}")

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", headers.get("Content-Type", "application/octet-stream"))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError) as exc:
            append_runtime_log("CLIENT_DISCONNECT", f"bytes_response status={status} error={exc}")

    _VIDEO_CHUNK_SIZE = 64 * 1024

    @staticmethod
    def _parse_range_header(spec: str, file_size: int) -> tuple[int, int] | None:
        """解析 Range 头（仅 bytes 单区间）：bytes=start-end / start- / -suffix。

        返回 (start, end) 闭区间；无 Range、非法或不可满足时返回 None（回落 200 全量）。
        """
        if not spec:
            return None
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", spec.strip())
        if not match:
            return None
        start_text, end_text = match.groups()
        if start_text == "" and end_text == "":
            return None
        if start_text == "":
            # 后缀区间：bytes=-N 表示最后 N 字节
            suffix = int(end_text)
            if suffix <= 0 or file_size <= 0:
                return None
            length = min(suffix, file_size)
            return (file_size - length, file_size - 1)
        start = int(start_text)
        if start >= file_size:
            return None
        if end_text == "":
            return (start, file_size - 1)
        end = int(end_text)
        if end < start:
            return None
        return (start, min(end, file_size - 1))

    def _send_video_file(self, video_path: Path, range_header: str) -> None:
        """发送视频文件：带合法 Range 时 206 + Content-Range 分块发送，否则 200 全量。"""
        try:
            file_size = video_path.stat().st_size
            if file_size <= 0:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Video file is empty."})
                return
            byte_range = self._parse_range_header(range_header, file_size)
            if byte_range is not None:
                start, end = byte_range
                status = HTTPStatus.PARTIAL_CONTENT
                content_range = f"bytes {start}-{end}/{file_size}"
            else:
                start = 0
                end = max(file_size - 1, 0)
                status = HTTPStatus.OK
                content_range = ""
            length = end - start + 1
            try:
                self.send_response(status)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if content_range:
                    self.send_header("Content-Range", content_range)
                self.end_headers()
                remaining = length
                with video_path.open("rb") as fh:
                    fh.seek(start)
                    while remaining > 0:
                        chunk = fh.read(min(self._VIDEO_CHUNK_SIZE, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError) as exc:
                append_runtime_log(
                    "CLIENT_DISCONNECT",
                    f"video_stream status={status} range={range_header!r} error={exc}",
                )
        except OSError as exc:
            append_runtime_log("VIDEO_READ_ERROR", f"path={video_path} error={exc}")
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "Video read failed."})

    def _generation_body(self, *, cloud: bool = False) -> dict[str, Any]:
        data = self._read_json_body(max_bytes=GENERATE_BODY_MAX_BYTES)
        provider = str(data.get("provider", DEFAULT_PROVIDER)).strip()
        if provider in LOCAL_TRIAL_PLANS and (os.getenv("AEGIS_ALLOW_TRIAL", "").strip() != "1" or
                                              (not cloud and provider not in build_local_trial_config())):
            raise ValueError("当前未启用该试用服务。")
        return data

    def _read_json_body(self, *, max_bytes: int | None = None) -> dict[str, Any]:
        # 默认兜底到生成上限：新路由漏传 max_bytes 时也不至于回到无限制读取。
        if max_bytes is None:
            max_bytes = GENERATE_BODY_MAX_BYTES
        raw_len = self.headers.get("Content-Length", "0")
        try:
            body_len = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length.") from exc
        if body_len <= 0:
            raise ValueError("Empty request body.")
        if max_bytes is not None and body_len > max_bytes:
            raise ValueError("请求体太大，请缩短问题后再试。")
        raw = self.rfile.read(body_len)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("Body must be valid JSON.") from exc
        # 非 dict payload（数组/字符串/标量）→ 400 中文错误，不得让后续线程异常
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象（{\"key\": value} 格式），不能是数组或字符串。")
        return payload

    def _local_launch(self) -> bool:
        return (getattr(self.server, "local_launch", False)
                and self.client_address[0] == "127.0.0.1"
                and self.headers.get("Host") in {
                    f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"
                })

    def _require_aegis_generate_token(self) -> bool:
        if (self.command == "POST" and self._local_launch()
                and self.headers.get("Origin") == "http://" + self.headers["Host"]
                and self.headers.get("X-Aegis-Local") == "1"):
            return True
        expected = aegis_generate_token()
        if not expected:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "ok": False,
                    "error": "Generate API is disabled. Set AEGIS_GENERATE_TOKEN.",
                },
            )
            return False
        provided = (self.headers.get("X-Aegis-Token") or "").strip()
        if provided != expected:
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "Missing or invalid X-Aegis-Token header."},
            )
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path

        if route == "/":
            self._send_html(make_index_html(local=self._local_launch()))
            return

        if route == "/instant-svg" or route.startswith("/instant-svg/"):
            rel = route[len("/instant-svg"):].lstrip("/")
            asset = load_instant_svg_asset(rel, local=self._local_launch())
            if asset is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found."})
                return
            body, content_type = asset
            self._send_bytes(HTTPStatus.OK, body, {"Content-Type": content_type})
            return

        if route == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "version": APP_VERSION,
                },
            )
            return

        if route == "/api/community/search":
            status, response = proxy_community_request(route, query=parsed.query)
            self._send_json(status, response)
            return

        if route == "/api/community/review/queue":
            status, response = proxy_community_request(
                route,
                query=strip_token_params_from_query(parsed.query),
                review_token=(self.headers.get("X-Review-Token") or "").strip(),
            )
            self._send_json(status, response)
            return

        if route.startswith("/api/jobs/"):
            job_id = route.rsplit("/", 1)[-1]
            snapshot = job_snapshot(job_id)
            if snapshot is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Job not found."})
                return
            self._send_json(HTTPStatus.OK, snapshot)
            return

        if route == "/api/bugs/recent":
            if not self._require_aegis_generate_token():
                return
            query = parse_qs(parsed.query)
            limit_raw = query.get("limit", ["20"])[0]
            request_id = query.get("requestId", [""])[0].strip()
            try:
                limit = int(limit_raw)
            except ValueError:
                limit = 20
            limit = max(1, min(200, limit))
            items = read_recent_bug_entries(limit, request_id=request_id or None)
            self._send_json(HTTPStatus.OK, {"ok": True, "count": len(items), "items": items})
            return

        if route == "/api/render/health":
            status, response = proxy_render_backend("/health")
            self._send_json(status, response)
            return

        if route.startswith("/api/render/status/"):
            job_id = route.split("/api/render/status/", 1)[-1]
            status, response = proxy_render_backend(f"/status/{job_id}")
            self._send_json(status, response)
            return

        if route.startswith("/api/render/download/"):
            job_id = route.split("/api/render/download/", 1)[-1]
            status, body, headers = proxy_render_backend_raw(f"/download/{job_id}")
            self._send_bytes(status, body, headers)
            return

        if route.startswith("/api/video/"):
            video_id = route.rsplit("/", 1)[-1]
            video_path = touch_video_cache(video_id)
            if not video_path or not video_path.exists():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Video not found."})
                return

            range_header = (self.headers.get("Range") or "").strip()
            self._send_video_file(video_path, range_header)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found."})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path

        if route == "/api/align":
            if not self._require_aegis_generate_token():
                return
            self._handle_align()
            return

        if route == "/api/svg/generate":
            if not self._require_aegis_generate_token():
                return
            self._handle_svg_generate()
            return

        if route == "/api/generate/start":
            if not self._require_aegis_generate_token():
                return
            self._handle_generate_start()
            return

        if route == "/api/vision/analyze":
            if not is_vision_public_enabled():
                status, response = disabled_vision_response()
                self._send_json(HTTPStatus(status), response)
                return
            try:
                payload = self._read_json_body(max_bytes=MAX_VISION_REQUEST_BYTES)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            status, response = analyze_image_payload(payload)
            self._send_json(status, response)
            return

        if route == "/api/render":
            try:
                payload = self._read_json_body(max_bytes=RENDER_BODY_MAX_BYTES)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            render_payload, error_payload = build_render_backend_submit_payload(payload)
            if error_payload is not None or render_payload is None:
                self._send_json(HTTPStatus.BAD_REQUEST, error_payload or {"ok": False, "error": "Invalid render payload."})
                return

            status, response = proxy_render_backend(
                "/render-async",
                method="POST",
                payload=render_payload,
                timeout=15,
            )
            self._send_json(status, response)
            return

        if route == "/api/community/works" or route.startswith("/api/community/works/"):
            try:
                payload = self._read_json_body(max_bytes=GENERATE_BODY_MAX_BYTES)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            status, response = proxy_community_request(route, method="POST", payload=payload)
            self._send_json(status, response)
            return

        if route != "/api/generate":
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found."})
            return

        if not self._require_aegis_generate_token():
            return

        if AEGIS_CLOUD_GENERATE_URL:
            try:
                payload = self._generation_body(cloud=True)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            status, response = proxy_cloud_generate(payload)
            self._send_json(status, response)
            return

        request_id = build_request_id()
        try:
            payload = self._generation_body()
        except ValueError as exc:
            append_bug_log(
                request_id=request_id,
                stage="request",
                severity="error",
                message="Invalid request payload",
                detail=str(exc),
            )
            status, err = json_error(
                str(exc),
                status=HTTPStatus.BAD_REQUEST,
                request_id=request_id,
            )
            self._send_json(status, err)
            return

        prompt = str(payload.get("prompt", "")).strip()
        provider_id = str(payload.get("provider", DEFAULT_PROVIDER)).strip() or DEFAULT_PROVIDER
        provider = resolve_provider(provider_id)
        api_key = str(payload.get("apiKey", "")).strip()
        model = str(payload.get("model", "")).strip() or provider.default_model or DEFAULT_MODEL
        base_url = str(payload.get("baseUrl", "")).strip()
        endpoint = str(payload.get("endpoint", "")).strip()
        scene_name = safe_scene_name(str(payload.get("sceneName", "GeneratedScene")))
        no_render = bool(payload.get("noRender", False))
        quality = str(payload.get("quality", "m")).strip().lower()
        if quality not in RENDER_QUALITY_FLAGS:
            quality = "m"

        try:
            temperature = float(payload.get("temperature", 0.2))
        except (TypeError, ValueError):
            temperature = 0.2
        temperature = max(0.0, min(1.0, temperature))

        request_context = {
            "provider": provider.id,
            "providerName": provider.name,
            "apiType": provider.api_type,
            "model": model,
            "baseUrl": base_url or provider.base_url,
            "endpoint": endpoint or provider.base_url,
            "sceneNameInput": scene_name,
            "temperature": temperature,
            "noRender": no_render,
            "promptLen": len(prompt),
            "promptHash": prompt_fingerprint(prompt) if prompt else None,
        }

        if len(prompt) < 6:
            detail = "Please provide a clearer learning question."
            append_bug_log(
                request_id=request_id,
                stage="validation",
                severity="warn",
                message="Prompt is too short",
                detail=detail,
                context=request_context,
            )
            status, err = json_error(
                "Prompt is too short.",
                status=HTTPStatus.BAD_REQUEST,
                detail=detail,
                request_id=request_id,
            )
            self._send_json(status, err)
            return

        if provider.requires_api_key and not api_key and provider_id not in build_local_trial_config():
            detail = f"Please paste your own {provider.name} API key in the form."
            append_bug_log(
                request_id=request_id,
                stage="validation",
                severity="warn",
                message="Missing API key",
                detail=detail,
                context=request_context,
            )
            status, err = json_error(
                "Missing API key.",
                status=HTTPStatus.BAD_REQUEST,
                detail=detail,
                request_id=request_id,
            )
            self._send_json(status, err)
            return

        if is_placeholder_api_key(api_key):
            detail = "Please use a real key generated in your own account."
            append_bug_log(
                request_id=request_id,
                stage="validation",
                severity="warn",
                message="Placeholder API key detected",
                detail=detail,
                context=request_context,
            )
            status, err = json_error(
                "Placeholder API key detected.",
                status=HTTPStatus.BAD_REQUEST,
                detail=detail,
                request_id=request_id,
            )
            self._send_json(status, err)
            return

        ensure_generated_dir()
        resolved_endpoint = endpoint or provider.base_url
        provider_name = provider.name
        max_attempts = 1 if no_render else MAX_RENDER_ATTEMPTS
        retry_feedback = ""
        last_code = ""
        last_scene_file: Path | None = None
        last_scene_name = scene_name
        last_notes: list[str] = []

        for attempt in range(1, max_attempts + 1):
            effective_prompt = prompt
            if retry_feedback:
                effective_prompt = (
                    f"{prompt}\n\n"
                    "# Previous render failed\n"
                    "Regenerate the complete Manim scene. Avoid LaTeX-dependent classes and hidden LaTeX helpers. "
                    "Use Text instead of Tex/MathTex and set BraceLabel(label_constructor=Text) when using labels. "
                    "Avoid unsupported Manim APIs from the error below.\n"
                    f"{retry_feedback[-1800:]}"
                )

            try:
                append_runtime_log(
                    "MODEL_REQUEST_START",
                    (
                        f"request_id={request_id} attempt={attempt}/{max_attempts} "
                        f"provider={provider.id} model={model} endpoint={resolved_endpoint}"
                    ),
                )
                raw_code, provider_name, resolved_endpoint = generate_code_with_llm(
                    provider_id=provider.id,
                    api_key=api_key,
                    base_url=base_url or None,
                    endpoint=(endpoint or DEFAULT_ZHIPU_ENDPOINT) if provider.id == "zhipu" else None,
                    model=model,
                    system_prompt=load_system_prompt(),
                    user_prompt=effective_prompt,
                    temperature=temperature,
                )
                request_context["endpoint"] = resolved_endpoint
                code = extract_python_only(raw_code)
                code, notes = apply_runtime_compatibility_fixes(code)
                if notes:
                    append_runtime_log(
                        "COMPATIBILITY_FIX",
                        f"request_id={request_id} attempt={attempt}/{max_attempts} {'; '.join(notes)}",
                    )
                append_runtime_log(
                    "MODEL_REQUEST_OK",
                    (
                        f"request_id={request_id} attempt={attempt}/{max_attempts} "
                        f"provider={provider.id} model={model} chars={len(code)}"
                    ),
                )
            except Exception as exc:
                detail = str(exc)
                append_runtime_log(
                    "MODEL_REQUEST_FAIL",
                    (
                        f"request_id={request_id} attempt={attempt}/{max_attempts} "
                        f"provider={provider.id} model={model} endpoint={resolved_endpoint} error={detail}"
                    ),
                )
                append_bug_log(
                    request_id=request_id,
                    stage="model",
                    severity="error",
                    message="Model request failed",
                    detail=detail,
                    context={**request_context, "attempt": attempt, "maxAttempts": max_attempts},
                )
                status, err = json_error(
                    "Model request failed.",
                    status=HTTPStatus.BAD_GATEWAY,
                    detail=detail,
                    request_id=request_id,
                )
                self._send_json(status, err)
                return

            detected_scene_name = detect_scene_name(code, scene_name)
            filename = f"scene_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:8]}.py"
            scene_file = GENERATED_DIR / filename
            scene_file.write_text(code.strip() + "\n", encoding="utf-8")
            last_code = code
            last_scene_file = scene_file
            last_scene_name = detected_scene_name
            last_notes = notes

            response: dict[str, Any] = {
                "ok": True,
                "requestId": request_id,
                "provider": provider.id,
                "providerName": provider_name,
                "endpoint": resolved_endpoint,
                "sceneName": detected_scene_name,
                "code": code,
                "codeFile": str(scene_file.relative_to(PROJECT_ROOT)),
                "attempt": attempt,
                "maxAttempts": max_attempts,
            }
            if notes:
                response["warnings"] = notes

            if no_render:
                response["message"] = "Code generated successfully. Render skipped."
                append_runtime_log(
                    "GENERATE_SKIP_RENDER",
                    f"request_id={request_id} file={scene_file.name} scene={detected_scene_name}",
                )
                self._send_json(HTTPStatus.OK, response)
                return

            try:
                render_scene(scene_file, detected_scene_name, quality)
                video_path = find_latest_video(scene_file, detected_scene_name)
                if video_path is None:
                    raise RuntimeError("Render completed but output video was not found.")
                video_duration = probe_video_duration(video_path)
                response["videoId"] = register_video(video_path)
                if video_duration is not None:
                    response["videoDuration"] = video_duration
                response["alignment"] = generate_alignment(
                    prompt=prompt,
                    code=code,
                    scene_name=detected_scene_name,
                    video_duration=video_duration,
                    llm_call=None,
                )
                append_runtime_log(
                    "ALIGNMENT_FALLBACK",
                    (
                        f"request_id={request_id} scene={detected_scene_name} "
                        "reason=initial_response_uses_fast_metadata_alignment"
                    ),
                )
                response["message"] = "Code generated and video rendered successfully."
                if attempt > 1:
                    response["message"] += f" Auto-retry succeeded on attempt {attempt}."
                append_runtime_log(
                    "RENDER_OK",
                    (
                        f"request_id={request_id} attempt={attempt}/{max_attempts} "
                        f"file={scene_file.name} scene={detected_scene_name} video={video_path}"
                    ),
                )
                self._send_json(HTTPStatus.OK, response)
                return
            except Exception as exc:
                detail = str(exc)
                append_runtime_log(
                    "RENDER_FAIL",
                    (
                        f"request_id={request_id} attempt={attempt}/{max_attempts} "
                        f"file={scene_file.name} scene={detected_scene_name} error={detail}"
                    ),
                )
                append_bug_log(
                    request_id=request_id,
                    stage="render",
                    severity="error",
                    message="Render failed",
                    detail=detail,
                    context={
                        **request_context,
                        "attempt": attempt,
                        "maxAttempts": max_attempts,
                        "sceneNameDetected": detected_scene_name,
                        "codeFile": str(scene_file.relative_to(PROJECT_ROOT)),
                        "warnings": notes,
                    },
                )
                if attempt < max_attempts:
                    retry_feedback = detail
                    append_runtime_log(
                        "RENDER_RETRY",
                        f"request_id={request_id} next_attempt={attempt + 1}/{max_attempts}",
                    )
                    continue

                status, err = json_error(
                    f"Render failed after {max_attempts} attempts.",
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                    detail=detail,
                    request_id=request_id,
                )
                err["attempt"] = attempt
                err["maxAttempts"] = max_attempts
                err["code"] = last_code
                if last_scene_file is not None:
                    err["codeFile"] = str(last_scene_file.relative_to(PROJECT_ROOT))
                err["sceneName"] = last_scene_name
                if last_notes:
                    err["warnings"] = last_notes
                self._send_json(status, err)
                return

    def _handle_generate_start(self) -> None:
        try:
            payload = self._generation_body()
        except ValueError as exc:
            request_id = build_request_id()
            append_bug_log(
                request_id=request_id,
                stage="request",
                severity="error",
                message="Invalid request payload",
                detail=str(exc),
            )
            status, err = json_error(
                str(exc),
                status=HTTPStatus.BAD_REQUEST,
                request_id=request_id,
            )
            self._send_json(status, err)
            return

        prompt = str(payload.get("prompt", "")).strip()
        job_id = create_job(prompt)
        emit_job_event(
            job_id,
            status="queued",
            stage="queued",
            student_message="任务已创建，正在准备把问题变成教学动画。",
            technical_message="GENERATE_JOB_CREATED",
        )
        thread = threading.Thread(target=run_generate_job, args=(job_id, payload), daemon=True)
        thread.start()
        self._send_json(
            HTTPStatus.ACCEPTED,
            {
                "ok": True,
                "jobId": job_id,
                "requestId": job_id,
                "statusUrl": f"/api/jobs/{job_id}",
            },
        )
        return

    def _build_alignment_response(
        self,
        *,
        request_id: str,
        prompt: str,
        code: str,
        scene_name: str,
        video_duration: float | None,
        provider_id: str,
        api_key: str,
        base_url: str | None,
        endpoint: str | None,
        model: str,
        temperature: float,
    ) -> dict[str, Any]:
        def call_alignment_model(system_prompt: str, user_prompt: str) -> str:
            raw_text, _provider_name, _resolved_endpoint = generate_code_with_llm(
                provider_id=provider_id,
                api_key=api_key,
                base_url=base_url,
                endpoint=endpoint,
                model=model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=min(0.4, temperature),
            )
            return raw_text

        alignment = generate_alignment(
            prompt=prompt,
            code=code,
            scene_name=scene_name,
            video_duration=video_duration,
            llm_call=call_alignment_model,
        )
        event_name = "ALIGNMENT_FALLBACK" if alignment.get("confidence") == "low" else "ALIGNMENT_OK"
        append_runtime_log(
            event_name,
            (
                f"request_id={request_id} scene={scene_name} "
                f"segments={len(alignment.get('segments', []))} confidence={alignment.get('confidence')}"
            ),
        )
        return alignment

    def _resolve_svg_provider(self) -> tuple[str, str, str] | None:
        """跟随主项目当前可用的 key：env 显式指定优先，否则按 .env 实际有 key 的 provider 自动选。

        返回 (provider_id, api_key, model)；主项目没配任何 key 时返回 None。
        """
        explicit = os.getenv("SVG_PROXY_PROVIDER", "").strip()
        if explicit:
            provider = resolve_provider(explicit)
            api_key = os.getenv(provider.api_key_placeholder, "").strip()
            if api_key:
                model = os.getenv("SVG_PROXY_MODEL", "").strip() or provider.default_model
                return provider.id, api_key, model
            return None
        # 自动探测：与主项目生成主力的优先级一致（MiniMax 是默认试用 provider）
        for candidate in ("minimax-token-cn", "zhipu", "kimi-code", "deepseek"):
            provider = resolve_provider(candidate)
            api_key = os.getenv(provider.api_key_placeholder, "").strip()
            if api_key and not is_placeholder_api_key(api_key):
                return provider.id, api_key, provider.default_model
        return None

    def _handle_svg_generate(self) -> None:
        """Instant SVG 服务端代理：跟随主项目当前可用的 key 生成教学 SVG，前端零配置。"""
        request_id = build_request_id()
        try:
            payload = self._read_json_body(max_bytes=SVG_BODY_MAX_BYTES)
        except ValueError as exc:
            status, err = json_error(
                str(exc),
                status=HTTPStatus.BAD_REQUEST,
                request_id=request_id,
            )
            self._send_json(status, err)
            return

        prompt = str(payload.get("prompt", "")).strip()
        system_prompt = str(payload.get("systemPrompt", "")).strip()
        if not prompt or not system_prompt:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "缺少 prompt 或 systemPrompt 字段", "requestId": request_id},
            )
            return

        resolved = self._resolve_svg_provider()
        if resolved is None:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "ok": False,
                    "error": "服务端没有可用的模型 Key（请参考主项目 .env 的 MINIMAX_API_KEY / BIGMODEL_API_KEY 配置），或在页面设置中手动填写。",
                    "requestId": request_id,
                },
            )
            return
        provider_id, api_key, model = resolved

        try:
            content, provider_name, _endpoint = generate_code_with_llm(
                provider_id=provider_id,
                api_key=api_key,
                base_url=None,
                endpoint=None,
                model=model,
                system_prompt=system_prompt,
                user_prompt=prompt,
                temperature=0.7,
                timeout=180,
            )
        except Exception as exc:  # noqa: BLE001 - 统一转成前端可读的中文错误
            append_runtime_log(
                "SVG_PROXY_FAIL",
                f"requestId={request_id} provider={provider_id} error={type(exc).__name__}: {str(exc)[:160]}",
            )
            self._send_json(
                HTTPStatus.BAD_GATEWAY,
                {"ok": False, "error": "模型服务暂不可用，请稍后重试或改用手动 Key。", "requestId": request_id},
            )
            return

        if not content.strip():
            self._send_json(
                HTTPStatus.BAD_GATEWAY,
                {"ok": False, "error": "模型返回内容为空，请重试。", "requestId": request_id},
            )
            return
        append_runtime_log("SVG_PROXY_OK", f"requestId={request_id} provider={provider_id} chars={len(content)}")
        self._send_json(HTTPStatus.OK, {"ok": True, "content": content, "provider": provider_name, "requestId": request_id})

    def _handle_align(self) -> None:
        request_id = build_request_id()
        try:
            payload = self._generation_body()
        except ValueError as exc:
            status, err = json_error(
                str(exc),
                status=HTTPStatus.BAD_REQUEST,
                request_id=request_id,
            )
            self._send_json(status, err)
            return

        prompt = str(payload.get("prompt", "")).strip()
        code = str(payload.get("code", "")).strip()
        scene_name = safe_scene_name(str(payload.get("sceneName", "GeneratedScene")))
        provider_id = str(payload.get("provider", DEFAULT_PROVIDER)).strip() or DEFAULT_PROVIDER
        provider = resolve_provider(provider_id)
        api_key = str(payload.get("apiKey", "")).strip()
        model = str(payload.get("model", "")).strip() or provider.default_model or DEFAULT_MODEL
        base_url = str(payload.get("baseUrl", "")).strip()
        endpoint = str(payload.get("endpoint", "")).strip()
        video_duration = optional_positive_float(payload.get("videoDuration"))

        try:
            temperature = float(payload.get("temperature", 0.2))
        except (TypeError, ValueError):
            temperature = 0.2
        temperature = max(0.0, min(1.0, temperature))

        # Resolve local trial plans (server-managed keys from env);
        # mirrors the trial resolution in run_generate_job so「重新对齐讲稿」
        # works under the trial entry. (G3)
        trial_plan = LOCAL_TRIAL_PLANS.get(provider_id)
        if trial_plan:
            resolved_trial = None
            for attempt in trial_plan["attempts"]:
                env_key = os.getenv(str(attempt["env"]), "").strip()
                if env_key:
                    resolved_trial = attempt
                    resolved_trial_api_key = env_key
                    break
            if resolved_trial:
                provider_id = str(resolved_trial["provider_id"])
                provider = resolve_provider(provider_id)
                api_key = resolved_trial_api_key
                model = str(resolved_trial["model"]) or provider.default_model or DEFAULT_MODEL
                base_url = ""
                endpoint = ""
            else:
                status, err = json_error(
                    "Local trial model is not configured.",
                    status=HTTPStatus.BAD_REQUEST,
                    detail="本地试用模型未配置：请设置 MINIMAX_API_KEY 环境变量。",
                    request_id=request_id,
                )
                self._send_json(status, err)
                return

        if len(prompt) < 6 or not code:
            status, err = json_error(
                "Prompt and code are required for alignment.",
                status=HTTPStatus.BAD_REQUEST,
                request_id=request_id,
            )
            self._send_json(status, err)
            return

        if provider.requires_api_key and not api_key:
            status, err = json_error(
                "Missing API key.",
                status=HTTPStatus.BAD_REQUEST,
                detail=f"Please paste your own {provider.name} API key in the form.",
                request_id=request_id,
            )
            self._send_json(status, err)
            return

        alignment = self._build_alignment_response(
            request_id=request_id,
            prompt=prompt,
            code=code,
            scene_name=scene_name,
            video_duration=video_duration,
            provider_id=provider.id,
            api_key=api_key,
            base_url=base_url or None,
            endpoint=(endpoint or DEFAULT_ZHIPU_ENDPOINT) if provider.id == "zhipu" else None,
            model=model,
            temperature=temperature,
        )
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "requestId": request_id,
                "alignment": alignment,
            },
        )

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep server logs concise and avoid accidentally printing user payloads.
        msg = fmt % args
        msg = redact_token_params(msg)
        print(f"[web] {self.address_string()} - {msg}")
        append_runtime_log("HTTP", msg)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Aegis web server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host")
    parser.add_argument("--port", type=int, default=8000, help="Bind port")
    parser.add_argument("--local-launch", action="store_true", help="Enable same-origin loopback use for this launch")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    ensure_generated_dir()
    ensure_runtime_log_dir()
    server = ThreadingHTTPServer((args.host, args.port), AegisWebHandler)
    server.local_launch = args.local_launch and server.server_address[0] == "127.0.0.1" and not aegis_generate_token()
    print(f"Aegis Web running at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
