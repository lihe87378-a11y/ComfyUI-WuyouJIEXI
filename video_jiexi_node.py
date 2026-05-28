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


API_URL = "https://jx.myls.cn/api/dspjx.php"
INPUT_SUBFOLDER = os.path.join("video", "wuyouJIEXI")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
URL_PATTERN = re.compile(r"https?://[^\s\"'<>]+")


class VideoJiexiError(RuntimeError):
    pass


class VideoJiexiAdapter:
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
            print(f"[wuyouJIEXI][video] 保存视频失败: {exc}")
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
        raise VideoJiexiError("未找到有效的短视频分享链接")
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


def parse_json_response(response):
    try:
        return response.json()
    except ValueError as exc:
        text = (response.text or "").strip()
        raise VideoJiexiError(f"接口没有返回有效 JSON: {text[:200]}") from exc


def parse_api_response(data, source_url):
    if not isinstance(data, dict):
        raise VideoJiexiError("接口返回格式错误: 根对象不是 JSON 对象")

    if not data.get("success"):
        message = response_error_message(data)
        raise VideoJiexiError(message or "接口返回解析失败")

    payload = data.get("data")
    if not isinstance(payload, dict):
        raise VideoJiexiError("接口返回格式错误: data 不是 JSON 对象")

    video_url = normalize_url(payload.get("video_url", ""))
    if not video_url:
        raise VideoJiexiError("接口响应中没有找到 video_url")

    title = str(payload.get("title") or "短视频")
    cover_url = normalize_url(payload.get("cover_url", ""))
    page_url = str(payload.get("page_url") or source_url)
    platform_url = str(payload.get("platform_url") or "")
    preview_url = str(payload.get("preview_url") or "")
    raw_data = payload.get("raw_data") if isinstance(payload.get("raw_data"), dict) else {}
    media_id = str(find_first_value(raw_data, ("aweme_id", "item_id", "video_id", "id")) or "")

    return {
        "title": title,
        "media_id": media_id,
        "cover_url": cover_url,
        "page_url": page_url,
        "video_url": video_url,
        "platform_url": platform_url,
        "preview_url": preview_url,
        "provider": API_URL,
        "raw_response": data,
    }


def call_parse_api(share_text, timeout):
    source_url = extract_first_url(share_text)
    response = requests.post(
        API_URL,
        headers=request_headers(),
        json={
            "url": share_text,
            "timeout": timeout,
        },
        timeout=timeout,
    )
    data = parse_json_response(response)
    if not response.ok:
        message = response_error_message(data)
        raise VideoJiexiError(f"接口请求失败 HTTP {response.status_code}: {message or response.text[:200]}")
    return parse_api_response(data, source_url)


def sanitize_filename(name):
    sanitized = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip()
    return sanitized[:80] or "short_video"


def build_output_path(title, media_id, video_url, filename_prefix):
    input_dir = Path(folder_paths.get_input_directory()) / INPUT_SUBFOLDER
    input_dir.mkdir(parents=True, exist_ok=True)
    prefix = sanitize_filename(filename_prefix) if filename_prefix else "short_video"
    suffix = media_id or hashlib.md5(video_url.encode("utf-8")).hexdigest()[:10]
    filename = f"{prefix}_{sanitize_filename(title)}_{suffix}.mp4"
    return input_dir / filename


def download_video(video_url, file_path, source_url, timeout):
    if file_path.exists() and file_path.stat().st_size > 0:
        return str(file_path)

    headers = download_headers(video_url, source_url)
    with requests.get(video_url, headers=headers, stream=True, timeout=timeout) as response:
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "").lower()
        if "text/html" in content_type or "application/json" in content_type:
            raise requests.RequestException(f"下载地址返回的不是视频内容: {content_type}")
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


class WuyouVideoJiexiParser:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "分享链接": ("STRING", {"default": "", "multiline": True}),
                "文件名前缀": ("STRING", {"default": "short_video", "multiline": False}),
                "请求超时": ("INT", {"default": 60, "min": 5, "max": 300}),
            },
        }

    RETURN_TYPES = (IO.VIDEO, IO.AUDIO, "STRING", "STRING", "STRING", "STRING", "STRING")
    RETURN_NAMES = ("视频", "音频", "标题", "本地路径", "视频URL", "页面URL", "响应信息")
    FUNCTION = "parse"
    CATEGORY = "wuyouJIEXI/视频"
    DESCRIPTION = "通过 jx.myls.cn 通用短视频接口解析并下载视频到 ComfyUI input 目录"
    OUTPUT_NODE = True

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")

    def parse(self, 分享链接, 文件名前缀="short_video", 请求超时=60):
        timeout = max(5, int(请求超时))

        try:
            result = call_parse_api(分享链接, timeout)
        except requests.RequestException as exc:
            raise RuntimeError(f"短视频接口请求失败: {exc}") from exc
        except VideoJiexiError as exc:
            raise RuntimeError(f"短视频接口解析失败: {exc}") from exc

        try:
            file_path = build_output_path(result["title"], result["media_id"], result["video_url"], 文件名前缀)
            local_path = download_video(result["video_url"], file_path, result["page_url"], timeout)
        except requests.RequestException as exc:
            raise RuntimeError(f"短视频下载失败: {exc}") from exc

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
                VideoJiexiAdapter(local_path),
                audio,
                result["title"],
                local_path,
                result["video_url"],
                result["page_url"],
                info_json,
            ),
        }


NODE_CLASS_MAPPINGS = {
    "WuyouVideoJiexiParser": WuyouVideoJiexiParser,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "WuyouVideoJiexiParser": "通用短视频解析下载【吴忧解析】",
}
