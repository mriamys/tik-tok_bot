import logging
import os
import shutil
import subprocess
import tempfile
import config

logger = logging.getLogger(__name__)


def run_cmd(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    """Единая обёртка для subprocess.run без всплывающего окна на Windows."""
    return subprocess.run(
        cmd,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def create_job_dir(video_id: str) -> str:
    """Создаёт изолированную временную папку для обработки одного ролика."""
    os.makedirs(config.TMP_DIR, exist_ok=True)
    return tempfile.mkdtemp(prefix=f"{video_id}_", dir=config.TMP_DIR)


def remove_job_dir(job_dir: str):
    """Безопасно удаляет временную папку задачи."""
    if job_dir and os.path.isdir(job_dir):
        shutil.rmtree(job_dir, ignore_errors=True)


def clean_stale_tmp_dir():
    """Очищает зависшие временные файлы после аварийного перезапуска при старте бота."""
    if os.path.isdir(config.TMP_DIR):
        for entry in os.listdir(config.TMP_DIR):
            path = os.path.join(config.TMP_DIR, entry)
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.remove(path)
            except OSError:
                pass


def get_video_dimensions(file_path: str):
    """Получить реальные размеры видео через ffprobe (устойчиво к лишним строкам/запятым)."""
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=p=0", file_path,
        ]
        result = run_cmd(cmd, timeout=10)
        if result.returncode == 0 and result.stdout.strip():
            first_line = result.stdout.strip().splitlines()[0]
            parts = [p for p in first_line.split(",") if p.strip().isdigit()]
            if len(parts) >= 2:
                return int(parts[0]), int(parts[1])
    except Exception as e:
        logger.error(f"Ошибка получения размеров {file_path}: {e}")
    return None, None


def generate_thumbnail(video_file: str, thumb_file: str) -> bool:
    """Генерация JPEG-превью для видео (макс. 320px по длинной стороне)."""
    try:
        cmd = [
            "ffmpeg", "-i", video_file,
            "-ss", "00:00:01.000",
            "-vframes", "1",
            "-vf", r"scale=if(gt(iw\,ih)\,320\,-2):if(gt(iw\,ih)\,-2\,320)",
            "-q:v", "3",
            "-y",
            thumb_file,
        ]
        result = run_cmd(cmd, timeout=30)
        if result.returncode == 0 and os.path.exists(thumb_file):
            return True
        logger.warning(f"Не удалось создать thumbnail: {result.stderr[:200]}")
        return False
    except Exception as e:
        logger.error(f"Ошибка создания thumbnail: {e}")
        return False


def reprocess_video_ffmpeg(input_file: str, output_file: str) -> bool:
    """Ремуксинг видео (-c copy +faststart) с фоллбэком на быстрый re-encode (CRF 20)."""
    try:
        cmd_copy = [
            "ffmpeg", "-i", input_file,
            "-c:v", "copy", "-c:a", "copy",
            "-movflags", "+faststart",
            "-y", output_file,
        ]
        result = run_cmd(cmd_copy, timeout=120)
        if result.returncode == 0 and os.path.exists(output_file) and os.path.getsize(output_file) > 0:
            return True

        logger.warning(f"Copy-режим не удался, пробуем re-encode: {result.stderr[:200]}")
        cmd_reencode = [
            "ffmpeg", "-i", input_file,
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-crf", "20", "-preset", "fast",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            "-y", output_file,
        ]
        result = run_cmd(cmd_reencode, timeout=600)
        return result.returncode == 0 and os.path.exists(output_file) and os.path.getsize(output_file) > 0
    except Exception as e:
        logger.error(f"Ошибка при переобработке видео: {e}")
        return False


def compress_video_to_size(input_file: str, output_file: str, target_mb: int = 44) -> bool:
    """Быстрое сжатие видео до target_mb с -preset veryfast и 720p при низком битрейте."""
    try:
        cmd_dur = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "csv=p=0", input_file,
        ]
        res = run_cmd(cmd_dur, timeout=10)
        dur_str = res.stdout.strip().splitlines()[0] if res.stdout.strip() else ""
        if not dur_str:
            return False
        duration = float(dur_str)
        if duration <= 0:
            return False

        audio_kbps = 96 if duration > 300 else 128
        target_bitrate_kbps = max(200, int((target_mb * 8192) / duration) - audio_kbps)

        cmd_compress = [
            "ffmpeg", "-i", input_file,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-pix_fmt", "yuv420p",
        ]
        if target_bitrate_kbps < 1000:
            cmd_compress.extend(["-vf", "scale='min(720,iw)':-2"])

        cmd_compress.extend([
            "-b:v", f"{target_bitrate_kbps}k",
            "-maxrate", f"{int(target_bitrate_kbps * 1.25)}k",
            "-bufsize", f"{target_bitrate_kbps * 2}k",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k",
            "-movflags", "+faststart",
            "-y", output_file,
        ])
        result = run_cmd(cmd_compress, timeout=600)
        return result.returncode == 0 and os.path.exists(output_file) and os.path.getsize(output_file) > 0
    except Exception as e:
        logger.error(f"Ошибка сжатия {input_file}: {e}")
        return False
