import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from urllib.parse import urlparse

import comfy.utils
import folder_paths
import requests
from comfy.comfy_types import IO
from comfy_extras.nodes_audio import load as load_audio


API_URL = "https://jx.myls.cn/api/douyin_parse.php"
INPUT_SUBFOLDER = os.path.join("video", "wuyouJIEXI")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
URL_PATTERN = re.compile(r"https?://[^\s\"'<>]+")


class DouyinParseError(RuntimeError):
    pass


class DouyinVideoAdapter:
    def __init__(self, video_path):
        self.video_path = video_path or ""

    def get_dimensions(self):
        return 720, 1280

    def save_to(self, output_path, format="auto", codec="auto", metadata=None):
        if not self.video_path or not os.path.exists(self.video_path):
            return False
        try:
            shutil.copyfile(self.video_path, output_path)
            return True
        except Exception as exc:
            print(f"[wuyouJIEXI][douyin] 保存视频失败: {exc}")
            return False


def request_headers():
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
    }


def download_headers(video_url, source_url=""):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "keep-alive",
    }
    if source_url:
        headers["Referer"] = source_url
    parsed = urlparse(video_url)
    if parsed.netloc.endswith("365yg.com") or "/video/tos/" in parsed.path:
        headers["Range"] = "bytes=0-"
    return headers


def extract_first_url(text):
    match = URL_PATTERN.search(text or "")
    if not match:
        raise DouyinParseError("未找到有效的抖音分享链接")
    return match.group(0).rstrip("，。,.!?；;)")


def normalize_url(url):
    if not isinstance(url, str) or not url.strip():
        return ""
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith(("http://", "https://")):
        return url
    return ""


def looks_like_video_url(url):
    url = normalize_url(url)
    if not url:
        return False
    lowered = url.lower()
    if lowered.endswith((".mp4", ".mov", ".m4v")):
        return True
    if any(token in lowered for token in ("mime_type=video", "video_mp4", "/video/tos/", "douyinvod", "snssdk", "365yg")):
        return True
    return False


def score_video_url(url, key_hint=""):
    lowered_key = (key_hint or "").lower()
    lowered_url = (url or "").lower()
    score = 0
    if lowered_key in {"video_url", "videourl", "download_url", "downloadurl", "play_url", "playurl"}:
        score += 100
    if any(token in lowered_key for token in ("video", "download", "play", "nwm", "nowatermark")):
        score += 40
    if "cover" in lowered_key or "image" in lowered_key or "avatar" in lowered_key:
        score -= 100
    if lowered_url.endswith(".mp4"):
        score += 30
    if "/video/tos/" in lowered_url or "video_mp4" in lowered_url:
        score += 20
    if "playwm" in lowered_url or "watermark" in lowered_url:
        score -= 20
    return score


def collect_video_urls(value, key_hint=""):
    candidates = []
    if isinstance(value, dict):
        for key, child in value.items():
            candidates.extend(collect_video_urls(child, str(key)))
    elif isinstance(value, list):
        for child in value:
            candidates.extend(collect_video_urls(child, key_hint))
    elif isinstance(value, str):
        for match in URL_PATTERN.findall(value):
            url = normalize_url(match.rstrip("，。,.!?；;)'\""))
            if looks_like_video_url(url):
                candidates.append((score_video_url(url, key_hint), url))
    return candidates


def find_first_value(value, keys):
    keys = {key.lower() for key in keys}
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).lower() in keys and child not in (None, ""):
                return child
        for child in value.values():
            found = find_first_value(child, keys)
            if found not in (None, ""):
                return found
    elif isinstance(value, list):
        for child in value:
            found = find_first_value(child, keys)
            if found not in (None, ""):
                return found
    return None


def response_error_message(data):
    message = find_first_value(data, ("message", "msg", "error", "reason"))
    return str(message) if message else ""


def parse_api_response(data, source_url):
    video_candidates = collect_video_urls(data)
    if not video_candidates:
        message = response_error_message(data)
        raise DouyinParseError(message or "接口响应中没有找到可下载的视频地址")

    video_url = max(video_candidates, key=lambda item: item[0])[1]
    title = find_first_value(data, ("title", "desc", "description", "text", "nickname")) or "抖音视频"
    aweme_id = find_first_value(data, ("aweme_id", "awemeid", "item_id", "itemid", "video_id", "videoid", "id"))
    cover_url = find_first_value(data, ("cover", "cover_url", "coverurl", "poster", "image", "thumbnail")) or ""
    page_url = find_first_value(data, ("page_url", "pageurl", "share_url", "shareurl", "url")) or source_url

    return {
        "title": str(title),
        "aweme_id": str(aweme_id or ""),
        "cover_url": normalize_url(str(cover_url)) if cover_url else "",
        "page_url": str(page_url),
        "video_url": video_url,
        "provider": API_URL,
        "raw_response": data,
    }


def call_parse_api(share_text, timeout):
    source_url = extract_first_url(share_text)
    payload = {
        "url": source_url,
        "timeout": timeout,
    }
    response = requests.post(
        API_URL,
        headers=request_headers(),
        json=payload,
        timeout=timeout,
    )
    try:
        data = response.json()
    except ValueError as exc:
        raise DouyinParseError(f"接口没有返回有效 JSON: {response.text[:200]}") from exc

    if not response.ok:
        message = response_error_message(data)
        raise DouyinParseError(f"接口请求失败 HTTP {response.status_code}: {message or response.text[:200]}")

    return parse_api_response(data, source_url)


def sanitize_filename(name):
    sanitized = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip()
    return sanitized[:80] or "douyin_video"


def build_output_path(title, aweme_id, video_url, filename_prefix):
    input_dir = Path(folder_paths.get_input_directory()) / INPUT_SUBFOLDER
    input_dir.mkdir(parents=True, exist_ok=True)
    prefix = sanitize_filename(filename_prefix) if filename_prefix else "douyin"
    suffix = aweme_id or hashlib.md5(video_url.encode("utf-8")).hexdigest()[:10]
    filename = f"{prefix}_{sanitize_filename(title)}_{suffix}.mp4"
    return input_dir / filename


def download_video(video_url, file_path, source_url, timeout):
    if file_path.exists() and file_path.stat().st_size > 0:
        return str(file_path)

    headers = download_headers(video_url, source_url)
    with requests.get(video_url, headers=headers, stream=True, timeout=timeout) as response:
        response.raise_for_status()
        total_size = int(response.headers.get("Content-Length", 0))
        downloaded = 0
        pbar = comfy.utils.ProgressBar(100)
        with file_path.open("wb") as file:
            for chunk in response.iter_content(chunk_size=1024 * 256):
                if not chunk:
                    continue
                file.write(chunk)
                if total_size:
                    downloaded += len(chunk)
                    pbar.update_absolute(min(100, downloaded * 100 // total_size))
        pbar.update_absolute(100)

    return str(file_path)


def load_audio_from_video(file_path):
    waveform, sample_rate = load_audio(file_path)
    return {"waveform": waveform.unsqueeze(0), "sample_rate": sample_rate}


class WuyouDouyinVideoParser:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "分享链接": ("STRING", {"default": "", "multiline": True}),
                "文件名前缀": ("STRING", {"default": "douyin", "multiline": False}),
                "请求超时": ("INT", {"default": 60, "min": 5, "max": 300}),
            },
        }

    RETURN_TYPES = (IO.VIDEO, IO.AUDIO, "STRING", "STRING", "STRING", "STRING", "STRING")
    RETURN_NAMES = ("视频", "音频", "标题", "本地路径", "视频URL", "页面URL", "响应信息")
    FUNCTION = "parse"
    CATEGORY = "wuyouJIEXI/视频"
    DESCRIPTION = "通过 jx.myls.cn 接口解析抖音短视频并下载到 ComfyUI input 目录"
    OUTPUT_NODE = True

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")

    def parse(self, 分享链接, 文件名前缀="douyin", 请求超时=60):
        timeout = max(5, int(请求超时))

        try:
            result = call_parse_api(分享链接, timeout)
            file_path = build_output_path(result["title"], result["aweme_id"], result["video_url"], 文件名前缀)
            local_path = download_video(result["video_url"], file_path, result["page_url"], timeout)
        except requests.RequestException as exc:
            raise RuntimeError(f"抖音视频下载失败: {exc}") from exc
        except DouyinParseError as exc:
            raise RuntimeError(f"抖音接口解析失败: {exc}") from exc

        result["file_path"] = local_path
        audio = None
        try:
            audio = load_audio_from_video(local_path)
            result["audio"] = {
                "has_audio": True,
                "sample_rate": audio["sample_rate"],
                "channels": int(audio["waveform"].shape[1]),
                "samples": int(audio["waveform"].shape[2]),
            }
        except Exception as exc:
            result["audio"] = {
                "has_audio": False,
                "error": str(exc),
            }

        info_json = json.dumps(result, ensure_ascii=False, indent=2)
        filename = os.path.basename(local_path)

        return {
            "ui": {
                "images": [{
                    "filename": filename,
                    "subfolder": INPUT_SUBFOLDER.replace(os.sep, "/"),
                    "type": "input",
                }],
                "animated": (True,),
            },
            "result": (
                DouyinVideoAdapter(local_path),
                audio,
                result["title"],
                local_path,
                result["video_url"],
                result["page_url"],
                info_json,
            ),
        }


NODE_CLASS_MAPPINGS = {
    "WuyouDouyinVideoParser": WuyouDouyinVideoParser,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "WuyouDouyinVideoParser": "抖音短视频解析下载【无忧解析】",
}
